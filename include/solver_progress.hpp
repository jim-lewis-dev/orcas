#ifndef SOLVER_PROGRESS_HPP
#define SOLVER_PROGRESS_HPP

#include <algorithm>
#include <chrono>
#include <condition_variable>
#include <filesystem>
#include <mutex>
#include <optional>
#include <stop_token>
#include <thread>
#include <utility>

// One cooperative stop source spans model preparation, hint completion, the
// primary solve and optional analysis. Expiry never interrupts validation or
// persistence. Remote workers pass no deadline and own their active-time clock.
class SolverJobControl {
public:
    using Clock = std::chrono::steady_clock;

    SolverJobControl(double seconds, Clock::time_point started,
                     std::filesystem::path stop_path = {})
        : stop_path_(std::move(stop_path)) {
        if (seconds > 0)
            deadline_ = started + std::chrono::duration_cast<Clock::duration>(
                std::chrono::duration<double>(seconds));
        check_stop();
        if (deadline_ || !stop_path_.empty())
            monitor_ = std::jthread([this](std::stop_token done) {
                while (!done.stop_requested() && !stop_.stop_requested()) {
                    auto wake_at = Clock::now() + std::chrono::milliseconds(50);
                    if (deadline_) wake_at = std::min(wake_at, *deadline_);
                    {
                        std::unique_lock lock(mutex_);
                        wake_.wait_until(lock, done, wake_at, [] { return false; });
                    }
                    if (!done.stop_requested()) check_stop();
                }
            });
    }

    std::stop_token stop_token() const {
        return deadline_ || !stop_path_.empty() ? stop_.get_token() : std::stop_token{};
    }

    bool stop_requested() {
        check_stop();
        return stop_.stop_requested();
    }

    // nullopt means unlimited; a zero remainder means exhausted, never unlimited.
    std::optional<double> remaining_seconds() {
        check_stop();
        if (!deadline_) return {};
        const double remaining = std::max(0.0, std::chrono::duration<double>(*deadline_ - Clock::now()).count());
        if (remaining == 0) stop_.request_stop();
        return remaining;
    }

private:
    void check_stop() {
        if (stop_.stop_requested()) return;
        if (deadline_ && Clock::now() >= *deadline_) {
            stop_.request_stop();
            return;
        }
        std::error_code error;
        if (!stop_path_.empty() && std::filesystem::exists(stop_path_, error))
            stop_.request_stop();
    }

    const std::filesystem::path stop_path_;
    std::optional<Clock::time_point> deadline_;
    std::stop_source stop_;
    std::mutex mutex_;
    std::condition_variable_any wake_;
    // Join before destroying the state read by the monitor.
    std::jthread monitor_;
};

#endif
