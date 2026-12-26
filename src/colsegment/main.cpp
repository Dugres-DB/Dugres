#include "dugres/segment.hpp"

#include <charconv>
#include <iostream>
#include <stdexcept>
#include <string>

using dugres::storage::Encoding;
using dugres::storage::SegmentStore;

namespace {
bool input_line(std::string& line) {
    line.clear();
    char character;
    while (std::cin.get(character)) {
        if (character == '\n') return true;
        if (line.size() >= 32) throw std::runtime_error("input line exceeds maximum INT64 text length");
        line.push_back(character);
    }
    return !line.empty();
}

void usage() {
    std::cerr << "Usage:\n"
              << "  dugres-segment write DIRECTORY < integers.txt\n"
              << "  dugres-segment inspect DIRECTORY ID\n"
              << "  dugres-segment read DIRECTORY ID\n"
              << "  dugres-segment archive DIRECTORY ARCHIVE ID\n"
              << "  dugres-segment fetch DIRECTORY ARCHIVE ID\n"
              << "Input contains one signed 64-bit integer or NULL per line.\n";
}
}

int main(int argc, char** argv) {
    try {
        if (argc < 3) { usage(); return 2; }
        const std::string command = argv[1];
        SegmentStore store(argv[2]);
        if (command == "write" && argc == 3) {
            std::vector<std::optional<std::int64_t>> values;
            std::string line;
            while (input_line(line)) {
                if (!line.empty() && line.back() == '\r') line.pop_back();
                if (values.size() >= SegmentStore::max_rows) throw std::runtime_error("segment row limit exceeded");
                if (line == "NULL") values.emplace_back(std::nullopt);
                else {
                    std::int64_t value;
                    const auto parsed = std::from_chars(line.data(), line.data() + line.size(), value);
                    if (parsed.ec != std::errc{} || parsed.ptr != line.data() + line.size()) {
                        throw std::runtime_error("invalid INT64 on input line " + std::to_string(values.size() + 1));
                    }
                    values.emplace_back(value);
                }
            }
            if (!std::cin.eof()) throw std::runtime_error("failed to read input");
            std::cout << store.seal(values) << '\n';
        } else if (command == "inspect" && argc == 4) {
            const auto meta = store.inspect(argv[3]);
            std::cout << "{\"id\":\"" << meta.id << "\",\"format_version\":1,\"rows\":" << meta.rows
                      << ",\"null_count\":" << meta.null_count << ",\"physical_width\":" << static_cast<int>(meta.physical_width)
                      << ",\"encoding\":\"" << (meta.encoding == Encoding::plain ? "plain" : "run_length")
                      << "\",\"minimum\":" << (meta.minimum ? std::to_string(*meta.minimum) : "null")
                      << ",\"maximum\":" << (meta.maximum ? std::to_string(*meta.maximum) : "null")
                      << ",\"stored_bytes\":" << meta.stored_bytes << "}\n";
        } else if (command == "read" && argc == 4) {
            for (const auto& value : store.read(argv[3])) std::cout << (value ? std::to_string(*value) : "NULL") << '\n';
        } else if ((command == "archive" || command == "fetch") && argc == 5) {
            SegmentStore archive(argv[3]);
            if (command == "archive") { store.archive(argv[4], archive); std::cout << "archived\n"; }
            else std::cout << (store.fetch_missing(argv[4], archive) ? "restored\n" : "already present\n");
        } else { usage(); return 2; }
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "dugres-segment: " << error.what() << '\n';
        return 1;
    }
}
