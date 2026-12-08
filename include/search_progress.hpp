#ifndef SEARCH_PROGRESS_HPP
#define SEARCH_PROGRESS_HPP

#include "json11.hpp"
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <string>
#include <thread>
#include <time.h>
#include <unistd.h>

// Private CLI/worker channel. Solver callbacks only update scalars; a monitor
// publishes at most four snapshots per second and can interrupt a quiet search.
class SearchProgress {
public:
    SearchProgress(std::filesystem::path progress_path, std::filesystem::path stop_path, bool maximize)
        : progress_path_(std::move(progress_path)), stop_path_(std::move(stop_path)), maximize_(maximize) {
        if (std::filesystem::weakly_canonical(progress_path_) == std::filesystem::weakly_canonical(stop_path_))
            throw std::runtime_error("progress and stop paths must be distinct");
        if (!publish(snapshot(), true))
            throw std::runtime_error("cannot create fresh progress file: " + progress_path_.string());
        check_stop();
        monitor_ = std::jthread([this](std::stop_token done) { monitor(done); });
    }

    std::stop_token stop_token() const { return stop_.get_token(); }

    void incumbent(double value) {
        // Public schedule objectives must be exact JSON integers.
        if (!std::isfinite(value) || std::trunc(value) != value || std::abs(value) > 9007199254740991.0)
            return;
        std::lock_guard lock(mutex_);
        if (objective_ && !(maximize_ ? value > *objective_ : value < *objective_)) return;
        objective_ = value;
        // The Linux worker uses the same clock to exclude inactive process
        // intervals. Wall-clock adjustments must not change the displayed age.
        timespec now{};
        if (::clock_gettime(CLOCK_MONOTONIC, &now) == 0)
            improved_at_ = static_cast<double>(now.tv_sec) + static_cast<double>(now.tv_nsec) / 1e9;
        else improved_at_.reset();
        dirty_ = true;
    }

    void bound(double value) {
        if (!std::isfinite(value)) return;
        std::lock_guard lock(mutex_);
        if (bound_ && !(maximize_ ? value < *bound_ : value > *bound_)) return;
        bound_ = value;
        dirty_ = true;
    }

    void exact_upper(int64_t value) {
        std::lock_guard lock(mutex_);
        if (!maximize_ || (exact_upper_ && *exact_upper_ <= value)) return;
        exact_upper_ = value;
        dirty_ = true;
    }

    std::optional<double> best_bound() {
        std::lock_guard lock(mutex_);
        return bound_;
    }

private:
    json11::Json snapshot() const {
        auto number = [](std::optional<double> v) {
            return v ? json11::Json(*v) : json11::Json();
        };
        json11::Json::object result{{"objective", number(objective_)}, {"best_bound", number(bound_)},
                                    {"last_improvement_monotonic", number(improved_at_)}};
        if (exact_upper_) result["exact_upper"] = std::to_string(*exact_upper_);
        return result;
    }

    // link() for the initial publication refuses to overwrite an existing file.
    // Later snapshots replace it atomically, without modifying the problem file.
    bool publish(const json11::Json &data, bool initial) const {
        std::string tmp = progress_path_.string() + ".XXXXXX";
        const int fd = ::mkstemp(tmp.data());
        if (fd < 0) return false;
        const auto bytes = data.dump();
        const auto count = ::write(fd, bytes.data(), bytes.size());
        bool ok = ::close(fd) == 0 && count == static_cast<ssize_t>(bytes.size());
        if (ok) {
            ok = (initial ? ::link(tmp.c_str(), progress_path_.c_str())
                          : ::rename(tmp.c_str(), progress_path_.c_str())) == 0;
        }
        if (initial || !ok) ::unlink(tmp.c_str());
        return ok;
    }

    void check_stop() {
        std::error_code error;
        if (!stop_.stop_requested() && std::filesystem::exists(stop_path_, error))
            stop_.request_stop();
    }

    void monitor(std::stop_token done) {
        bool warned = false;
        for (;;) {
            std::optional<json11::Json> data;
            {
                std::unique_lock lock(mutex_);
                wake_.wait_for(lock, done, std::chrono::milliseconds(250), [] { return false; });
                if (dirty_) {
                    data = snapshot();
                    dirty_ = false;
                }
            }
            if (data && !publish(*data, false)) {
                if (!warned) std::cerr << "Could not publish updated search progress\n";
                warned = true;
                std::lock_guard lock(mutex_);
                dirty_ = true;
            }
            if (done.stop_requested()) return;
            check_stop();
        }
    }

    const std::filesystem::path progress_path_, stop_path_;
    const bool maximize_;
    std::stop_source stop_;
    std::optional<int64_t> exact_upper_;
    std::mutex mutex_;
    std::condition_variable_any wake_;
    std::optional<double> objective_, bound_, improved_at_;
    bool dirty_ = false;
    // Destroy first, requesting stop and joining before releasing the fields it uses.
    std::jthread monitor_;
};

#endif
