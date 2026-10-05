#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <vector>
#include <sys/stat.h>
#include <unistd.h>

#include "echo_parser.hpp"
#include "echo_writer.hpp"
#include "echo_json.hpp"
#include "json_pretty.hpp"

namespace fs = std::filesystem;

static void usage() {
	std::cout << "Usage: echo INPUT.echo [-o OUTPUT.json] [--check]\n"
		<< "       echo --from-json INPUT.json [-o OUTPUT.echo] [--check]\n\n"
		<< "Compile Echo to ORCAS JSON, or convert an existing JSON model to Echo.\n"
		<< "Output defaults to stdout. Use - for stdin or stdout.\n"
		<< "--check validates the input without writing output.\n"
		<< "JSON conversion excludes saved solutions; it retains the problem definition.\n"
		<< "Echo does not run a solver.\n";
}

static std::string read_input(const std::string &name) {
	std::ostringstream contents;
	if (name == "-") {
		contents << std::cin.rdbuf();
		if (std::cin.bad()) throw std::runtime_error("could not read stdin");
	} else {
		std::ifstream input(name, std::ios::binary);
		if (!input) throw std::runtime_error("cannot open input: " + name);
		contents << input.rdbuf();
		if (input.bad()) throw std::runtime_error("could not read input: " + name);
	}
	return contents.str();
}

// Never truncate an existing output before the entire input is accepted.
static void write_output(const fs::path &path, const std::string &contents) {
	const auto status = fs::symlink_status(path);
	if (fs::is_symlink(status)) throw std::runtime_error("output must not be a symlink");
	if (fs::exists(status) && !fs::is_regular_file(status))
		throw std::runtime_error("output must be a regular file");
	struct stat previous{};
	const bool existing = ::stat(path.c_str(), &previous) == 0;
	std::string pattern = (path.parent_path() / ("." + path.filename().string() + ".tmp.XXXXXX")).string();
	std::vector<char> name(pattern.begin(), pattern.end());
	name.push_back('\0');
	const int fd = ::mkstemp(name.data());
	if (fd < 0) throw std::runtime_error("cannot create output: " + std::string(std::strerror(errno)));
	bool ok = true;
	if (existing && ::fchmod(fd, previous.st_mode & 0777) != 0) ok = false;
	size_t offset = 0;
	while (ok && offset < contents.size()) {
		const auto n = ::write(fd, contents.data() + offset, contents.size() - offset);
		if (n < 0 && errno == EINTR) continue;
		if (n <= 0) { ok = false; break; }
		offset += static_cast<size_t>(n);
	}
	if (ok && ::fsync(fd) != 0) ok = false;
	if (::close(fd) != 0) ok = false;
	if (ok && ::rename(name.data(), path.c_str()) != 0) ok = false;
	if (!ok) {
		::unlink(name.data());
		throw std::runtime_error("could not write complete output; existing output retained");
	}
}

int main(int argc, char **argv) {
	bool from_json = false, check = false, positional_only = false;
	std::string input, output;
	try {
		for (int i = 1; i < argc; ++i) {
			const std::string arg = argv[i];
			if (!positional_only && (arg == "--help" || arg == "-h")) { usage(); return 0; }
			if (!positional_only && arg == "--") { positional_only = true; continue; }
			if (!positional_only && arg == "--from-json") { from_json = true; continue; }
			if (!positional_only && arg == "--check") { check = true; continue; }
			if (!positional_only && (arg == "-o" || arg == "--output")) {
				if (++i >= argc || !output.empty()) throw std::runtime_error("specify one output path after -o");
				output = argv[i];
				if (output.empty()) throw std::runtime_error("output path must not be empty");
				continue;
			}
			if (!positional_only && arg != "-" && !arg.empty() && arg[0] == '-')
				throw std::runtime_error("unknown option: " + arg);
			if (!input.empty()) throw std::runtime_error("specify exactly one input file");
			input = arg;
		}
		if (input.empty()) { usage(); return 2; }
		if (check && !output.empty()) throw std::runtime_error("--check cannot be combined with -o");
		if (!output.empty() && output != "-" && input != "-") {
			std::error_code error;
			const bool same_file = fs::equivalent(input, output, error);
			if (same_file || fs::weakly_canonical(input) == fs::weakly_canonical(output))
				throw std::runtime_error("input and output must be different files");
		}
		const std::string text = read_input(input);
		std::string err;
		ProblemStatement problem;
		if (from_json) {
			const auto json = json11::Json::parse(text, err);
			if (!err.empty() || !echo::from_json(json, problem, err))
				throw std::runtime_error(input + ": " + err);
		} else if (!echo::parse(text, problem, err)) {
			throw std::runtime_error(input + ":" + err);
		}
		if (check) return 0;
		const std::string result = from_json ? echo::write(problem) : pretty_dump(problem.to_json(), 0, 2) + "\n";
		if (output.empty() || output == "-") {
			std::cout << result;
			if (!std::cout) throw std::runtime_error("could not write stdout");
		} else {
			write_output(fs::absolute(output), result);
		}
		return 0;
	} catch (const std::exception &error) {
		std::cerr << "echo: " << error.what() << "\n";
		return 1;
	}
}
