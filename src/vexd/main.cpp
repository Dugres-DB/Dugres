// SPDX-License-Identifier: MIT
#include "dugres/engine.hpp"
#ifdef DUGRES_WITH_VELOX
#include "dugres/velox_engine.hpp"
#endif

#include <arpa/inet.h>
#include <fcntl.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace {

using Clock = std::chrono::steady_clock;
std::atomic<bool> stopping{false};
static_assert(std::atomic<bool>::is_always_lock_free);

extern "C" void stop_handler(int) { stopping.store(true); }

class FileDescriptor {
 public:
  explicit FileDescriptor(int fd = -1) : fd_(fd) {}
  ~FileDescriptor() { if (fd_ >= 0) ::close(fd_); }
  FileDescriptor(const FileDescriptor&) = delete;
  FileDescriptor& operator=(const FileDescriptor&) = delete;
  int get() const { return fd_; }
 private:
  int fd_;
};

struct Options {
  std::string socket_path = "/var/run/dugres/vexd.sock";
  std::uint64_t memory_limit = dugres::kDefaultMemoryLimit;
  unsigned workers = 2;
  unsigned listen_backlog = 64;
  std::string spill_directory;
  std::uint64_t spill_limit = 1024ULL * 1024 * 1024;
  bool self_test = false;
};

std::uint64_t unsigned_argument(const std::string& text) {
  std::uint64_t value = 0;
  const auto [end, error] =
      std::from_chars(text.data(), text.data() + text.size(), value);
  if (error != std::errc{} || end != text.data() + text.size()) {
    throw std::runtime_error("expected an unsigned integer: " + text);
  }
  return value;
}

Options parse_options(int argc, char** argv) {
  Options options;
  for (int i = 1; i < argc; ++i) {
    const std::string argument = argv[i];
    if (argument == "--help") {
      std::cout << "DUGRES " << dugres::engine_backend() << " query daemon\n"
                   "Usage: vexd [--socket PATH] [--memory-limit BYTES] "
                   "[--workers N] [--listen-backlog N] [--spill-dir PATH] [--spill-limit BYTES] [--self-test]\n";
      std::exit(0);
    }
    if (argument == "--self-test") {
      options.self_test = true;
      continue;
    }
    if (i + 1 >= argc) {
      throw std::runtime_error("missing value for " + argument);
    }
    if (argument == "--socket") {
      options.socket_path = argv[++i];
    } else if (argument == "--memory-limit") {
      options.memory_limit = unsigned_argument(argv[++i]);
      if (options.memory_limit < 65536 || options.memory_limit > (1ULL << 40)) {
        throw std::runtime_error("memory limit must be between 65536 bytes and 1 TiB");
      }
    } else if (argument == "--spill-dir") {
      options.spill_directory = argv[++i];
    } else if (argument == "--spill-limit") {
      options.spill_limit = unsigned_argument(argv[++i]);
    } else if (argument == "--listen-backlog") {
      const auto backlog = unsigned_argument(argv[++i]);
      if (backlog == 0 || backlog > 4096) {
        throw std::runtime_error("listen backlog must be between 1 and 4096");
      }
      options.listen_backlog = static_cast<unsigned>(backlog);
    } else if (argument == "--workers") {
      const auto workers = unsigned_argument(argv[++i]);
      if (workers == 0 || workers > 32) {
        throw std::runtime_error("worker count must be between 1 and 32");
      }
      options.workers = static_cast<unsigned>(workers);
    } else {
      throw std::runtime_error("unknown argument: " + argument);
    }
  }
  if (options.socket_path.empty() || options.socket_path.front() != '/') {
    throw std::runtime_error("socket path must be absolute");
  }
  if (options.memory_limit / options.workers < 65536) {
    throw std::runtime_error("memory limit must reserve at least 65536 bytes per worker");
  }
  return options;
}

bool transfer(int fd, void* data, std::size_t size, bool write,
              Clock::time_point deadline) {
  auto* position = static_cast<unsigned char*>(data);
  while (size > 0 && !stopping.load()) {
    if (Clock::now() >= deadline) {
      return false;
    }
    pollfd descriptor{fd, static_cast<short>(write ? POLLOUT : POLLIN), 0};
    const int ready = ::poll(&descriptor, 1, 100);
    if (ready < 0) {
      if (errno == EINTR) continue;
      return false;
    }
    if (ready == 0) continue;
    if ((descriptor.revents & (POLLERR | POLLNVAL)) != 0) return false;
    const auto transferred =
        write ? ::send(fd, position, size, MSG_NOSIGNAL)
              : ::recv(fd, position, size, 0);
    if (transferred < 0) {
      if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) continue;
      return false;
    }
    if (transferred == 0) return false;
    position += transferred;
    size -= static_cast<std::size_t>(transferred);
  }
  return size == 0;
}

void send_response(int fd, const dugres::QueryResponse& response,
                   Clock::time_point deadline) {
  std::string payload;
  if (response.ByteSizeLong() > dugres::kMaxFrameBytes) {
    auto error = dugres::failure(response.query_id(), "result exceeds the 8 MiB response frame limit");
    error.set_version(response.version());
    send_response(fd, error, deadline);
    return;
  }
  if (!response.SerializeToString(&payload)) return;
  auto length = htonl(static_cast<std::uint32_t>(payload.size()));
  if (!transfer(fd, &length, sizeof(length), true, deadline)) return;
  transfer(fd, payload.data(), payload.size(), true, deadline);
}

void serve_connection(int fd, std::uint64_t memory_limit) {
  const auto deadline = Clock::now() + std::chrono::seconds(5);
  std::uint32_t network_length = 0;
  if (!transfer(fd, &network_length, sizeof(network_length), false, deadline)) return;
  const std::size_t length = ntohl(network_length);
  if (length == 0 || length > dugres::kMaxFrameBytes) {
    send_response(fd, dugres::failure(0, "invalid PlanIR frame length"), deadline);
    return;
  }
  // Packed varints can expand substantially into repeated int64 storage. Leave
  // room for growth in the protobuf allocator before parsing untrusted bytes.
  if (length > (memory_limit - 65536) / 24) {
    send_response(fd, dugres::failure(0, "frame exceeds daemon memory limit"), deadline);
    return;
  }
  std::string payload(length, '\0');
  if (!transfer(fd, payload.data(), payload.size(), false, deadline)) return;
  dugres::QueryRequest request;
  if (!request.ParseFromArray(payload.data(), static_cast<int>(payload.size()))) {
    send_response(fd, dugres::failure(0, "malformed PlanIR protobuf"), deadline);
    return;
  }
  // Closing the backend socket cancels work in addition to its own deadline.
  // Each worker owns one request; a terminated backend cannot leave a long
  // relational task occupying that worker indefinitely.
  const auto cancelled = [fd]() {
    if (stopping.load()) return true;
    char next;
    const auto status = ::recv(fd, &next, 1, MSG_PEEK | MSG_DONTWAIT);
    return status == 0 || (status < 0 && errno != EAGAIN &&
                           errno != EWOULDBLOCK && errno != EINTR);
  };
  auto response = dugres::evaluate(request, memory_limit, cancelled);
  const auto backend = dugres::engine_backend();
  response.set_engine_backend(backend.data(), backend.size());
  send_response(fd, response, Clock::now() + std::chrono::seconds(5));
}

class Listener {
 public:
  explicit Listener(const std::string& path, unsigned backlog) : path_(path) {
    if (path.size() >= sizeof(sockaddr_un::sun_path)) {
      throw std::runtime_error("Unix socket path is too long");
    }
    struct stat existing{};
    if (::lstat(path.c_str(), &existing) == 0) {
      // Never remove a file or socket belonging to another user, and never
      // replace a live service. Only a refused same-user socket is stale.
      if (!S_ISSOCK(existing.st_mode) || existing.st_uid != ::geteuid()) {
        throw std::runtime_error("socket path already exists and is not a same-user socket");
      }
      FileDescriptor probe(::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0));
      sockaddr_un address{};
      address.sun_family = AF_UNIX;
      std::memcpy(address.sun_path, path.c_str(), path.size() + 1);
      if (probe.get() < 0 || ::connect(probe.get(), reinterpret_cast<sockaddr*>(&address),
                                      sizeof(address)) == 0 || errno != ECONNREFUSED) {
        throw std::runtime_error("socket path is already in use");
      }
      if (::unlink(path.c_str()) != 0) {
        throw std::runtime_error("cannot remove stale socket");
      }
    } else if (errno != ENOENT) {
      throw std::runtime_error("cannot inspect socket path");
    }
    fd_ = ::socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd_ < 0) throw std::runtime_error("cannot create Unix socket");
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    std::memcpy(address.sun_path, path.c_str(), path.size() + 1);
    const mode_t old_mask = ::umask(0177);
    const int bound = ::bind(fd_, reinterpret_cast<sockaddr*>(&address), sizeof(address));
    const int bind_error = errno;
    ::umask(old_mask);
    if (bound != 0) {
      ::close(fd_);
      fd_ = -1;
      throw std::runtime_error("cannot bind Unix socket: " + std::string(std::strerror(bind_error)));
    }
    if (::lstat(path.c_str(), &identity_) != 0 || ::listen(fd_, static_cast<int>(backlog)) != 0) {
      ::close(fd_);
      fd_ = -1;
      ::unlink(path.c_str());
      throw std::runtime_error("cannot listen on Unix socket");
    }
  }
  ~Listener() {
    if (fd_ >= 0) ::close(fd_);
    struct stat current{};
    if (::lstat(path_.c_str(), &current) == 0 &&
        current.st_dev == identity_.st_dev && current.st_ino == identity_.st_ino) {
      ::unlink(path_.c_str());
    }
  }
  int get() const { return fd_; }
 private:
  std::string path_;
  int fd_ = -1;
  struct stat identity_{};
};

void worker(int listener, std::uint64_t memory_limit) {
  while (!stopping.load()) {
    pollfd descriptor{listener, POLLIN, 0};
    const int ready = ::poll(&descriptor, 1, 100);
    if (ready < 0) {
      if (errno == EINTR) continue;
      stopping.store(true);
      return;
    }
    if (ready == 0) continue;
    const int fd = ::accept4(listener, nullptr, nullptr, SOCK_CLOEXEC | SOCK_NONBLOCK);
    if (fd < 0) {
      if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK) continue;
      stopping.store(true);
      return;
    }
    FileDescriptor connection(fd);
    try {
      serve_connection(fd, memory_limit);
    } catch (const std::exception& error) {
      send_response(fd, dugres::failure(0, "engine request failed"),
                    Clock::now() + std::chrono::seconds(1));
      std::cerr << "vexd: request failed: " << error.what() << '\n';
    }
  }
}

bool self_test() {
  dugres::QueryRequest request;
  request.set_version(dugres::kProtocolVersion);
  request.set_aggregate(dugres::COUNT);
  auto response = dugres::evaluate(request, dugres::kDefaultMemoryLimit);
  if (!response.error().empty() || !response.has_result() || response.result() != 0) return false;
  request.set_aggregate(dugres::SUM);
  request.add_values(std::numeric_limits<std::int64_t>::max());
  request.add_values(1);
  response = dugres::evaluate(request, dugres::kDefaultMemoryLimit);
  if (response.error().empty()) return false;
  request.add_values(-1);
  response = dugres::evaluate(request, dugres::kDefaultMemoryLimit);
  return response.error().empty() && response.has_result() &&
         response.result() == std::numeric_limits<std::int64_t>::max();
}

}  // namespace

int main(int argc, char** argv) {
  try {
    const auto options = parse_options(argc, argv);
#ifdef DUGRES_WITH_VELOX
    dugres::configure_velox_engine({options.spill_directory,
                                   options.spill_limit / options.workers,
                                   options.memory_limit});
#else
    if (!options.spill_directory.empty())
      throw std::runtime_error("spilling requires the Velox product build");
#endif
    if (options.self_test) {
      if (!self_test()) throw std::runtime_error("self-test failed");
      std::cout << "DUGRES query evaluator self-test passed\n";
      return 0;
    }
    struct sigaction action{};
    action.sa_handler = stop_handler;
    ::sigemptyset(&action.sa_mask);
    if (::sigaction(SIGTERM, &action, nullptr) != 0 ||
        ::sigaction(SIGINT, &action, nullptr) != 0) {
      throw std::runtime_error("cannot install signal handlers");
    }
    Listener listener(options.socket_path, options.listen_backlog);
    std::cout << "DUGRES " << dugres::engine_backend() << " query daemon listening on " << options.socket_path
              << " with " << options.workers << " workers and backlog " << options.listen_backlog << std::endl;
    std::vector<std::thread> workers;
    try {
      for (unsigned i = 0; i < options.workers; ++i) {
        workers.emplace_back(worker, listener.get(), options.memory_limit / options.workers);
      }
    } catch (...) {
      stopping.store(true);
      for (auto& thread : workers) thread.join();
      throw;
    }
    for (auto& thread : workers) thread.join();
    return 0;
  } catch (const std::exception& error) {
    std::cerr << "vexd: " << error.what() << '\n';
    return 1;
  }
}
