#include "dugres/segment.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <cerrno>
#include <climits>
#include <cstring>
#include <fcntl.h>
#include <limits>
#include <stdexcept>
#include <string_view>
#include <sys/random.h>
#include <sys/stat.h>
#include <unistd.h>
#include <utility>

namespace dugres::storage {
namespace {

constexpr std::size_t header_size = 80;
constexpr std::size_t checksum_offset = 64;
constexpr std::array<std::uint8_t, 8> magic{'D', 'S', 'E', 'G', '0', '0', '0', '1'};
using Bytes = std::vector<std::uint8_t>;

class File {
public:
    explicit File(int fd = -1) : fd_(fd) {}
    ~File() { if (fd_ >= 0) ::close(fd_); }
    File(const File&) = delete;
    File& operator=(const File&) = delete;
    [[nodiscard]] int get() const { return fd_; }
    int release() { return std::exchange(fd_, -1); }
private:
    int fd_;
};

[[noreturn]] void fail(const std::string& operation) {
    throw std::runtime_error(operation + ": " + std::strerror(errno));
}

void require(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

std::string file_name(const std::string& id) {
    require(id.size() == 32 && std::all_of(id.begin(), id.end(), [](unsigned char c) {
        return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
    }), "segment ID must contain exactly 32 lowercase hexadecimal characters");
    return id + ".dseg";
}

int open_directory(const std::filesystem::path& path) {
    require(!path.empty(), "segment directory must not be empty");
    int current = ::open(path.is_absolute() ? "/" : ".", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (current < 0) fail("open directory root");
    try {
        for (const auto& component : path) {
            const auto name = component.string();
            if (name == "/" || name == "." || name.empty()) continue;
            require(name != "..", "parent traversal is not allowed in a segment directory");
            const bool created = ::mkdirat(current, name.c_str(), 0700) == 0;
            if (!created && errno != EEXIST) fail("create segment directory");
            const int next = ::openat(current, name.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
            if (next < 0) fail("open segment directory without following symlinks");
            if (created && (::fsync(next) < 0 || ::fsync(current) < 0)) {
                const int saved_errno = errno;
                ::close(next);
                errno = saved_errno;
                fail("sync newly created segment directory");
            }
            ::close(current);
            current = next;
        }
        return current;
    } catch (...) {
        ::close(current);
        throw;
    }
}

std::string random_id() {
    std::array<std::uint8_t, 16> random{};
    std::size_t done = 0;
    while (done < random.size()) {
        const auto count = ::getrandom(random.data() + done, random.size() - done, 0);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) fail("generate segment ID");
        done += static_cast<std::size_t>(count);
    }
    constexpr char digits[] = "0123456789abcdef";
    std::string result;
    result.reserve(32);
    for (const auto byte : random) {
        result.push_back(digits[byte >> 4]);
        result.push_back(digits[byte & 15]);
    }
    return result;
}

void put(Bytes& bytes, std::size_t position, std::uint64_t value, std::size_t width) {
    for (std::size_t i = 0; i < width; ++i) bytes.at(position + i) = static_cast<std::uint8_t>(value >> (i * 8));
}

void append(Bytes& bytes, std::uint64_t value, std::size_t width) {
    const auto position = bytes.size();
    bytes.resize(position + width);
    put(bytes, position, value, width);
}

std::uint64_t get(std::span<const std::uint8_t> bytes, std::size_t position, std::size_t width) {
    require(position <= bytes.size() && width <= bytes.size() - position, "truncated segment field");
    std::uint64_t value = 0;
    for (std::size_t i = 0; i < width; ++i) value |= static_cast<std::uint64_t>(bytes[position + i]) << (i * 8);
    return value;
}

std::int64_t signed_value(std::span<const std::uint8_t> bytes, std::size_t position, std::size_t width) {
    auto bits = get(bytes, position, width);
    if (width < 8 && (bits & (std::uint64_t{1} << (width * 8 - 1)))) {
        bits |= std::numeric_limits<std::uint64_t>::max() << (width * 8);
    }
    return std::bit_cast<std::int64_t>(bits);
}

std::uint32_t checksum(std::span<const std::uint8_t> bytes) {
    std::uint32_t crc = 0xffffffffU;
    for (std::size_t i = 0; i < bytes.size(); ++i) {
        const auto byte = (i >= checksum_offset && i < checksum_offset + 4) ? 0 : bytes[i];
        crc ^= byte;
        for (int bit = 0; bit < 8; ++bit) crc = (crc >> 1) ^ (0xedb88320U & (0U - (crc & 1U)));
    }
    return ~crc;
}

std::uint8_t narrow_width(std::int64_t minimum, std::int64_t maximum) {
    if (minimum >= INT8_MIN && maximum <= INT8_MAX) return 1;
    if (minimum >= INT16_MIN && maximum <= INT16_MAX) return 2;
    if (minimum >= INT32_MIN && maximum <= INT32_MAX) return 4;
    return 8;
}

struct Decoded {
    SegmentMeta meta;
    std::vector<std::optional<std::int64_t>> values;
};

Decoded decode(std::span<const std::uint8_t> bytes, const std::string& id, bool collect) {
    require(bytes.size() >= header_size && bytes.size() <= SegmentStore::max_file_bytes, "invalid segment file size");
    require(std::equal(magic.begin(), magic.end(), bytes.begin()), "invalid segment magic");
    require(get(bytes, 8, 2) == 1 && get(bytes, 10, 2) == header_size, "unsupported segment format version");
    require(get(bytes, checksum_offset, 4) == checksum(bytes), "segment checksum mismatch");
    require(std::all_of(bytes.begin() + 68, bytes.begin() + header_size, [](auto v) { return v == 0; }), "nonzero reserved segment fields");
    Decoded result;
    auto& meta = result.meta;
    meta.id = id;
    meta.physical_width = bytes[12];
    require(meta.physical_width == 1 || meta.physical_width == 2 || meta.physical_width == 4 || meta.physical_width == 8, "invalid physical integer width");
    require(bytes[13] <= 1, "unsupported segment encoding");
    meta.encoding = static_cast<Encoding>(bytes[13]);
    const auto flags = get(bytes, 14, 2);
    require(flags <= 1, "unsupported segment flags");
    meta.rows = get(bytes, 16, 8);
    meta.null_count = get(bytes, 24, 8);
    require(meta.rows <= SegmentStore::max_rows && meta.null_count <= meta.rows, "invalid segment row counts");
    require(flags == static_cast<std::uint64_t>(meta.rows != meta.null_count), "invalid zone-map presence flag");
    if (flags) {
        meta.minimum = signed_value(bytes, 32, 8);
        meta.maximum = signed_value(bytes, 40, 8);
        require(*meta.minimum <= *meta.maximum, "invalid segment zone map");
        require(narrow_width(*meta.minimum, *meta.maximum) == meta.physical_width, "inconsistent physical integer width");
    } else {
        require(get(bytes, 32, 8) == 0 && get(bytes, 40, 8) == 0 && meta.physical_width == 1, "invalid all-NULL metadata");
    }
    const auto bitmap_bytes = get(bytes, 48, 8);
    const auto payload_bytes = get(bytes, 56, 8);
    require(bitmap_bytes == (meta.rows + 7) / 8, "invalid null bitmap size");
    require(bitmap_bytes <= bytes.size() - header_size && payload_bytes == bytes.size() - header_size - bitmap_bytes, "invalid segment payload size");
    const auto payload_start = header_size + static_cast<std::size_t>(bitmap_bytes);
    if (meta.rows % 8 != 0) {
        require((bytes[header_size + bitmap_bytes - 1] >> (meta.rows % 8)) == 0, "nonzero null bitmap padding");
    }
    if (collect) result.values.reserve(static_cast<std::size_t>(meta.rows));
    std::uint64_t observed_nulls = 0;
    std::optional<std::int64_t> observed_min, observed_max;
    const auto accept = [&](std::uint64_t row, std::int64_t value) {
        const bool is_null = (bytes[header_size + row / 8] & (1U << (row % 8))) != 0;
        if (is_null) {
            require(value == 0, "noncanonical NULL placeholder");
            ++observed_nulls;
            if (collect) result.values.emplace_back(std::nullopt);
        } else {
            observed_min = observed_min ? std::min(*observed_min, value) : value;
            observed_max = observed_max ? std::max(*observed_max, value) : value;
            if (collect) result.values.emplace_back(value);
        }
    };
    if (meta.encoding == Encoding::plain) {
        require(payload_bytes == meta.rows * meta.physical_width, "invalid plain segment payload size");
        for (std::uint64_t row = 0; row < meta.rows; ++row) {
            accept(row, signed_value(bytes, payload_start + row * meta.physical_width, meta.physical_width));
        }
    } else {
        const std::size_t run_bytes = 4 + meta.physical_width;
        require(payload_bytes % run_bytes == 0, "truncated run-length entry");
        std::uint64_t row = 0;
        std::optional<std::int64_t> previous;
        for (std::size_t position = payload_start; position < bytes.size(); position += run_bytes) {
            const auto count = get(bytes, position, 4);
            require(count > 0 && count <= meta.rows - row, "invalid segment run length");
            const auto value = signed_value(bytes, position + 4, meta.physical_width);
            require(!previous || *previous != value, "noncanonical adjacent equal runs");
            previous = value;
            for (std::uint64_t i = 0; i < count; ++i) accept(row++, value);
        }
        require(row == meta.rows, "run lengths do not cover segment rows");
    }
    require(observed_nulls == meta.null_count && observed_min == meta.minimum && observed_max == meta.maximum, "segment statistics do not match column data");
    meta.stored_bytes = bytes.size();
    return result;
}

Bytes encode(std::span<const std::optional<std::int64_t>> values) {
    require(values.size() <= SegmentStore::max_rows, "segment row limit exceeded");
    std::optional<std::int64_t> minimum, maximum;
    std::uint64_t null_count = 0;
    for (const auto& value : values) {
        if (value) {
            minimum = minimum ? std::min(*minimum, *value) : *value;
            maximum = maximum ? std::max(*maximum, *value) : *value;
        } else ++null_count;
    }
    const auto width = minimum ? narrow_width(*minimum, *maximum) : 1;
    Bytes plain, runs;
    plain.reserve(values.size() * width);
    std::size_t start = 0;
    while (start < values.size()) {
        const auto value = values[start].value_or(0);
        std::size_t end = start + 1;
        while (end < values.size() && values[end].value_or(0) == value) ++end;
        append(runs, end - start, 4);
        append(runs, std::bit_cast<std::uint64_t>(value), width);
        start = end;
    }
    for (const auto& value : values) append(plain, std::bit_cast<std::uint64_t>(value.value_or(0)), width);
    const bool use_runs = runs.size() < plain.size();
    const auto& payload = use_runs ? runs : plain;
    const auto bitmap_bytes = (values.size() + 7) / 8;
    Bytes result(header_size + bitmap_bytes, 0);
    std::copy(magic.begin(), magic.end(), result.begin());
    put(result, 8, 1, 2);
    put(result, 10, header_size, 2);
    result[12] = width;
    result[13] = static_cast<std::uint8_t>(use_runs ? Encoding::run_length : Encoding::plain);
    put(result, 14, minimum.has_value(), 2);
    put(result, 16, values.size(), 8);
    put(result, 24, null_count, 8);
    put(result, 32, std::bit_cast<std::uint64_t>(minimum.value_or(0)), 8);
    put(result, 40, std::bit_cast<std::uint64_t>(maximum.value_or(0)), 8);
    put(result, 48, bitmap_bytes, 8);
    put(result, 56, payload.size(), 8);
    for (std::size_t row = 0; row < values.size(); ++row) {
        if (!values[row]) result[header_size + row / 8] |= 1U << (row % 8);
    }
    result.insert(result.end(), payload.begin(), payload.end());
    put(result, checksum_offset, checksum(result), 4);
    return result;
}

} // namespace

bool SegmentMeta::may_match(std::int64_t lower, std::int64_t upper) const {
    return lower <= upper && minimum && maximum && *maximum >= lower && *minimum <= upper;
}

SegmentStore::SegmentStore(const std::filesystem::path& directory) : directory_fd_(open_directory(directory)) {}
SegmentStore::~SegmentStore() { if (directory_fd_ >= 0) ::close(directory_fd_); }
SegmentStore::SegmentStore(SegmentStore&& other) noexcept : directory_fd_(std::exchange(other.directory_fd_, -1)) {}
SegmentStore& SegmentStore::operator=(SegmentStore&& other) noexcept {
    if (this != &other) {
        if (directory_fd_ >= 0) ::close(directory_fd_);
        directory_fd_ = std::exchange(other.directory_fd_, -1);
    }
    return *this;
}

std::vector<std::uint8_t> SegmentStore::load(const std::string& id) const {
    const auto name = file_name(id);
    File file(::openat(directory_fd_, name.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK));
    if (file.get() < 0) fail("open segment");
    struct stat status{};
    if (::fstat(file.get(), &status) < 0) fail("stat segment");
    require(S_ISREG(status.st_mode), "segment is not a regular file");
    require(status.st_size >= static_cast<off_t>(header_size) && status.st_size <= static_cast<off_t>(max_file_bytes), "invalid segment file size");
    Bytes bytes(static_cast<std::size_t>(status.st_size));
    std::size_t done = 0;
    while (done < bytes.size()) {
        const auto count = ::read(file.get(), bytes.data() + done, bytes.size() - done);
        if (count < 0 && errno == EINTR) continue;
        if (count < 0) fail("read segment");
        require(count != 0, "segment was truncated while reading");
        done += static_cast<std::size_t>(count);
    }
    std::uint8_t extra;
    ssize_t count;
    do { count = ::read(file.get(), &extra, 1); } while (count < 0 && errno == EINTR);
    if (count < 0) fail("verify segment length");
    require(count == 0, "segment grew while reading");
    return bytes;
}

bool SegmentStore::install(const std::string& id, std::span<const std::uint8_t> bytes) {
    const auto name = file_name(id);
    const auto temporary = "." + id + "." + random_id() + ".tmp";
    File file(::openat(directory_fd_, temporary.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600));
    if (file.get() < 0) fail("create segment temporary file");
    bool linked = false;
    try {
        std::size_t done = 0;
        while (done < bytes.size()) {
            const auto count = ::write(file.get(), bytes.data() + done, bytes.size() - done);
            if (count < 0 && errno == EINTR) continue;
            if (count <= 0) fail("write segment");
            done += static_cast<std::size_t>(count);
        }
        if (::fchmod(file.get(), 0444) < 0) fail("seal segment permissions");
        if (::fsync(file.get()) < 0) fail("sync sealed segment");
        if (::linkat(directory_fd_, temporary.c_str(), directory_fd_, name.c_str(), 0) < 0) {
            if (errno != EEXIST) fail("publish sealed segment");
            const auto existing = load(id);
            require(existing.size() == bytes.size() && std::equal(existing.begin(), existing.end(), bytes.begin()), "segment ID collision or corrupt existing segment");
        } else linked = true;
        if (::unlinkat(directory_fd_, temporary.c_str(), 0) < 0) fail("remove segment temporary file");
        if (::fsync(directory_fd_) < 0) fail("sync segment directory");
        return linked;
    } catch (...) {
        ::unlinkat(directory_fd_, temporary.c_str(), 0);
        throw;
    }
}

std::string SegmentStore::seal(std::span<const std::optional<std::int64_t>> values) {
    const auto bytes = encode(values);
    const auto id = random_id();
    require(install(id, bytes), "random segment ID collision");
    return id;
}

SegmentMeta SegmentStore::inspect(const std::string& id) const {
    return decode(load(id), id, false).meta;
}

std::vector<std::optional<std::int64_t>> SegmentStore::read(const std::string& id) const {
    return decode(load(id), id, true).values;
}

void SegmentStore::archive(const std::string& id, SegmentStore& archive_store) const {
    const auto bytes = load(id);
    (void)decode(bytes, id, false);
    archive_store.install(id, bytes);
}

bool SegmentStore::fetch_missing(const std::string& id, const SegmentStore& archive_store) {
    const auto name = file_name(id);
    struct stat status{};
    if (::fstatat(directory_fd_, name.c_str(), &status, AT_SYMLINK_NOFOLLOW) == 0) {
        (void)inspect(id);
        return false;
    }
    if (errno != ENOENT) fail("check missing segment");
    const auto bytes = archive_store.load(id);
    (void)decode(bytes, id, false);
    return install(id, bytes);
}

} // namespace dugres::storage
