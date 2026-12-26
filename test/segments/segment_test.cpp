#include "dugres/segment.hpp"

#include <algorithm>
#include <array>
#include <atomic>
#include <climits>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iostream>
#include <random>
#include <signal.h>
#include <stdexcept>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>

using dugres::storage::Encoding;
using dugres::storage::SegmentStore;
using Values = std::vector<std::optional<std::int64_t>>;
namespace fs = std::filesystem;

namespace {
std::size_t checks = 0;

void check(bool condition, const std::string& description) {
    ++checks;
    if (!condition) throw std::runtime_error("check failed: " + description);
}

template<class Function> void rejects(Function&& function, const std::string& description) {
    bool rejected = false;
    try { function(); } catch (const std::exception&) { rejected = true; }
    check(rejected, description);
}

struct TemporaryDirectory {
    fs::path path;
    TemporaryDirectory() {
        std::array<char, 64> pattern{};
        const std::string prefix = "/tmp/dugres-segments-XXXXXX";
        std::copy(prefix.begin(), prefix.end(), pattern.begin());
        const auto* directory = ::mkdtemp(pattern.data());
        if (!directory) throw std::runtime_error("cannot create test directory");
        path = directory;
    }
    ~TemporaryDirectory() {
        std::error_code ignored;
        fs::permissions(path, fs::perms::owner_all, fs::perm_options::add, ignored);
        fs::remove_all(path, ignored);
    }
};

std::vector<std::uint8_t> bytes(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    return {std::istreambuf_iterator<char>(input), std::istreambuf_iterator<char>()};
}

void write_bytes(const fs::path& path, const std::vector<std::uint8_t>& content) {
    if (fs::exists(path)) fs::permissions(path, fs::perms::owner_write, fs::perm_options::add);
    std::ofstream output(path, std::ios::binary | std::ios::trunc);
    output.write(reinterpret_cast<const char*>(content.data()), static_cast<std::streamsize>(content.size()));
    if (!output) throw std::runtime_error("cannot write test segment");
}

void update_checksum(std::vector<std::uint8_t>& content) {
    std::uint32_t crc = 0xffffffffU;
    for (std::size_t i = 0; i < content.size(); ++i) {
        crc ^= (i >= 64 && i < 68) ? 0 : content[i];
        for (int bit = 0; bit < 8; ++bit) crc = (crc >> 1) ^ (0xedb88320U & (0U - (crc & 1U)));
    }
    crc = ~crc;
    for (int i = 0; i < 4; ++i) content[64 + i] = static_cast<std::uint8_t>(crc >> (i * 8));
}

void round_trip(SegmentStore& store, const Values& values, std::uint8_t expected_width) {
    const auto id = store.seal(values);
    const auto meta = store.inspect(id);
    check(store.read(id) == values, "round-trip values and NULLs");
    check(meta.rows == values.size(), "row count");
    check(meta.physical_width == expected_width, "physical integer narrowing");
    check(meta.id == id && id.size() == 32, "generated segment ID");
    check(meta.null_count == static_cast<std::uint64_t>(std::count(values.begin(), values.end(), std::nullopt)), "NULL count");
}

void format_tests(SegmentStore& store) {
    round_trip(store, {}, 1);
    round_trip(store, {std::nullopt}, 1);
    round_trip(store, Values(1000, std::nullopt), 1);
    round_trip(store, {0, 0, std::nullopt, 0, -128, 127}, 1);
    round_trip(store, {-129, 128, std::nullopt, 32767, -32768}, 2);
    round_trip(store, {-32769, 32768, std::nullopt, INT32_MAX, INT32_MIN}, 4);
    round_trip(store, {INT64_MIN, INT64_MAX, std::nullopt, -1, 0, 1}, 8);
    round_trip(store, {-1, -1, -1, -1, -1, -1, -1}, 1);
    const auto repeated = store.seal(Values(10000, -3));
    const auto repeated_meta = store.inspect(repeated);
    check(repeated_meta.encoding == Encoding::run_length, "adaptive run-length encoding");
    check(repeated_meta.stored_bytes < 1500, "repeated values are compressed");
    check(repeated_meta.may_match(-3, -3), "inclusive zone-map boundary");
    check(repeated_meta.may_match(INT64_MIN, INT64_MAX), "full-range zone-map match");
    check(!repeated_meta.may_match(-2, 5), "zone-map upper exclusion");
    check(!repeated_meta.may_match(-9, -4), "zone-map lower exclusion");
    check(!repeated_meta.may_match(1, -1), "empty predicate interval");
    check(!store.inspect(store.seal(Values(10, std::nullopt))).may_match(INT64_MIN, INT64_MAX), "all-NULL zone-map exclusion");

    std::mt19937_64 random(715302);
    for (int iteration = 0; iteration < 100; ++iteration) {
        Values input;
        const auto rows = random() % 512;
        for (std::size_t row = 0; row < rows; ++row) {
            if (random() % 5 == 0) input.emplace_back(std::nullopt);
            else input.emplace_back(static_cast<std::int64_t>(random() % 100000) - 50000);
        }
        const auto id = store.seal(input);
        check(store.read(id) == input, "randomized NULL and signed INT64 round trip");
    }
    rejects([&] { (void)store.seal(Values(SegmentStore::max_rows + 1, 0)); }, "reject row-limit overflow");
}

void archive_tests(SegmentStore& store, const fs::path& root) {
    SegmentStore archive(root / "archive");
    SegmentStore restored(root / "restored");
    const Values input{10, 20, std::nullopt, 30};
    const auto id = store.seal(input);
    store.archive(id, archive);
    check(archive.read(id) == input, "archived segment contents");
    store.archive(id, archive);
    check(archive.read(id) == input, "archive operation is idempotent");
    check(restored.fetch_missing(id, archive), "fetch missing segment");
    check(restored.read(id) == input, "restored segment contents");
    check(!restored.fetch_missing(id, archive), "fetch preserves existing segment");
    const auto conflicting_id = store.seal({});
    const auto conflicting_source = root / "store" / (conflicting_id + ".dseg");
    write_bytes(root / "archive" / (id + ".dseg"), bytes(conflicting_source));
    rejects([&] { store.archive(id, archive); }, "archive never overwrites conflicting immutable segment");
    check(store.read(id) == input, "archive collision preserves original source");
    rejects([&] { restored.fetch_missing(std::string(32, 'f'), archive); }, "missing archive segment is reported");
}

void corruption_tests(SegmentStore& store, const fs::path& root) {
    const auto id = store.seal(Values{1, std::nullopt, 127, -3});
    const auto path = root / "store" / (id + ".dseg");
    const auto original = bytes(path);
    auto corrupted = original;
    corrupted.back() ^= 1;
    write_bytes(path, corrupted);
    rejects([&] { (void)store.read(id); }, "checksum rejects data corruption");
    for (const std::size_t size : {std::size_t{0}, std::size_t{79}, original.size() - 1}) {
        corrupted.assign(original.begin(), original.begin() + size);
        write_bytes(path, corrupted);
        rejects([&] { (void)store.inspect(id); }, "reject truncated segment");
    }
    for (const auto offset : {0, 8, 10, 12, 13, 14, 16, 24, 32, 40, 48, 56, 68, 80}) {
        corrupted = original;
        corrupted[offset] ^= 0xff;
        update_checksum(corrupted);
        write_bytes(path, corrupted);
        rejects([&] { (void)store.inspect(id); }, "reject internally invalid checksummed metadata or bitmap");
    }
    corrupted = original;
    corrupted.push_back(0);
    update_checksum(corrupted);
    write_bytes(path, corrupted);
    rejects([&] { (void)store.read(id); }, "reject trailing data");
    write_bytes(path, original);
    check(store.read(id) == Values({1, std::nullopt, 127, -3}), "valid segment remains readable");

    const auto run_id = store.seal(Values(100, 1));
    const auto run_path = root / "store" / (run_id + ".dseg");
    corrupted = bytes(run_path);
    const std::size_t run_start = 80 + (100 + 7) / 8;
    corrupted[run_start] = 0;
    update_checksum(corrupted);
    write_bytes(run_path, corrupted);
    rejects([&] { (void)store.read(run_id); }, "reject zero-length run");
}

void path_tests(SegmentStore& store, const fs::path& root) {
    rejects([&] { (void)store.inspect("../outside"); }, "reject segment ID traversal");
    rejects([&] { (void)store.inspect(std::string(32, 'A')); }, "reject noncanonical segment ID");
    fs::create_directory_symlink(root / "store", root / "directory-link");
    rejects([&] { SegmentStore symlink(root / "directory-link"); }, "reject symlink store root");
    rejects([&] { SegmentStore symlink(root / "directory-link" / "child"); }, "reject symlink ancestor");
    rejects([&] { SegmentStore traversal(root / "store" / ".." / "other"); }, "reject parent traversal in store path");
    const auto id = store.seal(Values{1});
    const auto alias = std::string(32, 'a');
    fs::create_symlink(root / "store" / (id + ".dseg"), root / "store" / (alias + ".dseg"));
    rejects([&] { (void)store.read(alias); }, "reject segment symlink");
    const auto directory_id = std::string(32, 'b');
    fs::create_directory(root / "store" / (directory_id + ".dseg"));
    rejects([&] { (void)store.read(directory_id); }, "reject nonregular segment");
    write_bytes(root / "store" / ".unfinished.tmp", {1, 2, 3});
    check(store.read(id) == Values({1}), "orphan temporary file does not affect sealed segment");
    const auto permissions = fs::status(root / "store" / (id + ".dseg")).permissions();
    check((permissions & fs::perms::owner_write) == fs::perms::none, "sealed files have no write permission");
}

void concurrency_tests(SegmentStore& store) {
    std::atomic<int> completed{0};
    std::vector<std::thread> workers;
    for (int worker = 0; worker < 8; ++worker) {
        workers.emplace_back([&, worker] {
            try {
                const Values input{worker, std::nullopt, -worker};
                for (int iteration = 0; iteration < 10; ++iteration) {
                    const auto id = store.seal(input);
                    if (store.read(id) != input) return;
                }
                ++completed;
            } catch (...) {}
        });
    }
    for (auto& worker : workers) worker.join();
    check(completed == 8, "concurrent writers publish independent complete segments");
}

void process_crash_tests(const fs::path& root) {
    for (const auto delay_us : {0U, 1000U, 10000U, 100000U}) {
        const auto directory = root / ("crash-" + std::to_string(delay_us));
        SegmentStore recovered(directory);
        int notification[2];
        if (::pipe(notification) < 0) throw std::runtime_error("cannot create crash-test pipe");
        const auto child = ::fork();
        if (child < 0) throw std::runtime_error("cannot fork crash-test writer");
        if (child == 0) {
            ::close(notification[0]);
            try {
                SegmentStore writer(directory);
                const Values values(100000, 23);
                (void)writer.seal(values);
                const char ready = 'R';
                if (::write(notification[1], &ready, 1) != 1) ::_exit(2);
                ::close(notification[1]);
                for (;;) (void)writer.seal(values);
            } catch (...) { ::_exit(1); }
        }
        ::close(notification[1]);
        char ready = 0;
        const auto received = ::read(notification[0], &ready, 1);
        ::close(notification[0]);
        if (received != 1 || ready != 'R') {
            int status;
            (void)::waitpid(child, &status, 0);
            throw std::runtime_error("crash-test writer failed before sealing initial segment");
        }
        if (delay_us) ::usleep(delay_us);
        if (::kill(child, SIGKILL) < 0) throw std::runtime_error("cannot kill crash-test writer");
        int status;
        if (::waitpid(child, &status, 0) != child) throw std::runtime_error("cannot reap crash-test writer");
        check(WIFSIGNALED(status) && WTERMSIG(status) == SIGKILL, "writer terminated during repeated sealing");
        std::size_t sealed = 0;
        for (const auto& entry : fs::directory_iterator(directory)) {
            if (entry.path().extension() != ".dseg") continue;
            const auto meta = recovered.inspect(entry.path().stem().string());
            check(meta.rows == 100000 && meta.null_count == 0 && meta.minimum == 23 && meta.maximum == 23,
                  "all published segments validate after writer SIGKILL");
            ++sealed;
        }
        check(sealed > 0, "initial durable segment survives writer SIGKILL");
    }
}
}

int main() {
    try {
        TemporaryDirectory temporary;
        SegmentStore store(temporary.path / "store");
        format_tests(store);
        archive_tests(store, temporary.path);
        corruption_tests(store, temporary.path);
        path_tests(store, temporary.path);
        concurrency_tests(store);
        process_crash_tests(temporary.path);
        std::cout << "Immutable segment tests passed: " << checks << " checks\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
