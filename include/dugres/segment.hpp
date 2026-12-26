#pragma once

#include <cstdint>
#include <filesystem>
#include <optional>
#include <span>
#include <string>
#include <vector>

namespace dugres::storage {

enum class Encoding : std::uint8_t { plain = 0, run_length = 1 };

struct SegmentMeta {
    std::string id;
    std::uint64_t rows{};
    std::uint64_t null_count{};
    std::uint8_t physical_width{};
    Encoding encoding{};
    std::optional<std::int64_t> minimum;
    std::optional<std::int64_t> maximum;
    std::uint64_t stored_bytes{};

    // SQL comparisons never match NULL. Bounds are inclusive.
    [[nodiscard]] bool may_match(std::int64_t lower, std::int64_t upper) const;
};

// A standalone immutable INT64 segment store. PostgreSQL transaction visibility
// and table access are deliberately outside this library's persistence contract.
class SegmentStore {
public:
    static constexpr std::uint64_t max_rows = 1'000'000;
    static constexpr std::uint64_t max_file_bytes = 16 * 1024 * 1024;

    explicit SegmentStore(const std::filesystem::path& directory);
    ~SegmentStore();
    SegmentStore(const SegmentStore&) = delete;
    SegmentStore& operator=(const SegmentStore&) = delete;
    SegmentStore(SegmentStore&& other) noexcept;
    SegmentStore& operator=(SegmentStore&& other) noexcept;

    [[nodiscard]] std::string seal(std::span<const std::optional<std::int64_t>> values);
    [[nodiscard]] SegmentMeta inspect(const std::string& id) const;
    [[nodiscard]] std::vector<std::optional<std::int64_t>> read(const std::string& id) const;
    void archive(const std::string& id, SegmentStore& archive) const;
    // Returns true when a missing segment is installed; an existing segment is
    // verified and left untouched. Missing or corrupt archive data is an error.
    bool fetch_missing(const std::string& id, const SegmentStore& archive);

private:
    int directory_fd_{-1};
    [[nodiscard]] std::vector<std::uint8_t> load(const std::string& id) const;
    bool install(const std::string& id, std::span<const std::uint8_t> bytes);
};

} // namespace dugres::storage
