#ifndef INCUMBENT_SNAPSHOT_HPP
#define INCUMBENT_SNAPSHOT_HPP

#include "json11.hpp"
#include <cerrno>
#include <cmath>
#include <condition_variable>
#include <filesystem>
#include <functional>
#include <iostream>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <thread>
#include <unistd.h>

namespace incumbent_snapshot {

// First publication refuses an existing destination. Replacement is an atomic
// rename of a complete file; readers holding the old inode retain a full copy.
inline bool atomic_write(const std::filesystem::path &path, const std::string &bytes, bool first) {
    std::string temporary = path.string() + ".tmp.XXXXXX";
    const int fd = ::mkstemp(temporary.data());
    if (fd < 0) return false;
    bool ok = true;
    size_t offset = 0;
    while (offset < bytes.size()) {
        const auto count = ::write(fd, bytes.data() + offset, bytes.size() - offset);
        if (count < 0 && errno == EINTR) continue;
        if (count <= 0) { ok = false; break; }
        offset += static_cast<size_t>(count);
    }
    if (ok && ::fsync(fd) != 0) ok = false;
    if (::close(fd) != 0) ok = false;
    if (ok) ok = (first ? ::link(temporary.c_str(), path.c_str())
                       : ::rename(temporary.c_str(), path.c_str())) == 0;
    if (first || !ok) ::unlink(temporary.c_str());
    return ok;
}

// One active candidate plus one newest pending candidate, irrespective of the
// number of improvements. Serialization, validation and disk I/O never run in
// a solver callback. Score publication follows successful candidate publication.
template<class Candidate> class Publisher {
public:
    using Render = std::function<json11::Json(Candidate &, std::string &)>;
    Publisher(std::filesystem::path path, bool maximize, Render render,
              std::function<void(double)> published)
        : path_(std::move(path)), maximize_(maximize), render_(std::move(render)),
          published_(std::move(published)) {
        if (std::filesystem::symlink_status(path_).type() != std::filesystem::file_type::not_found)
            throw std::runtime_error("incumbent file must not already exist: " + path_.string());
        worker_ = std::jthread([this](std::stop_token stop) { run(stop); });
    }
    ~Publisher() { flush(); }
    void submit(double score, Candidate candidate) {
        if (!std::isfinite(score) || std::trunc(score) != score || std::abs(score) > 9007199254740991.0)
            return;
        std::lock_guard lock(mutex_);
        if (accepted_ && (maximize_ ? score < *accepted_ : score > *accepted_)) return;
        accepted_ = score;
        pending_.emplace(Pending{score, std::move(candidate)});
        wake_.notify_all();
    }
    void flush() {
        std::unique_lock lock(mutex_);
        flushing_ = true;
        wake_.notify_all();
        wake_.wait(lock, [&] { return !pending_ && !active_; });
        flushing_ = false;
    }
private:
    struct Pending { double score; Candidate candidate; };
    void run(std::stop_token stop) {
        bool first = true, warned = false;
        for (;;) {
            std::optional<Pending> current;
            {
                std::unique_lock lock(mutex_);
                wake_.wait(lock, stop, [&] { return pending_.has_value(); });
                if (!pending_) return;
                // Coalesce bursts without delaying an explicit flush at shutdown.
                wake_.wait_for(lock, stop, std::chrono::milliseconds(250), [&] { return flushing_; });
                current = std::move(pending_);
                pending_.reset();
                active_ = true;
            }
            std::string error;
            bool ok = false;
            try {
                const auto data = render_(current->candidate, error);
                ok = error.empty() && data.is_object() && atomic_write(path_, data.dump() + "\n", first);
                if (ok) {
                    first = false;
                    published_(current->score);
                }
            } catch (const std::exception &failure) { error = failure.what(); }
            if (!ok && !warned) {
                std::cerr << "Could not publish incumbent snapshot" << (error.empty() ? "" : ": " + error) << "\n";
                warned = true;
            }
            {
                std::lock_guard lock(mutex_);
                active_ = false;
                wake_.notify_all();
            }
        }
    }
    std::filesystem::path path_;
    bool maximize_;
    Render render_;
    std::function<void(double)> published_;
    std::mutex mutex_;
    std::condition_variable_any wake_;
    std::optional<Pending> pending_;
    std::optional<double> accepted_;
    bool active_ = false, flushing_ = false;
    // Joins before callback, mutex and candidate storage are destroyed.
    std::jthread worker_;
};

} // namespace incumbent_snapshot
#endif
