#pragma once
#include "lab.hpp"
#include <functional>

namespace lab {
struct Run {
    Device device;
    unsigned count;
    U64 shutter;
    Result result;
};
using RunObserver = std::function<void(const Run&)>;
struct Report {
    unsigned requested=0, received=0, completed=0;
    std::vector<Run> runs;
    std::map<std::string,std::vector<double>> setting_samples;
    bool ok() const { return completed == requested && received == requested; }
};
struct PreparedDiagnostic { State state; unsigned count; U64 shutter; U64 iso=100, aperture=0; bool production=false; std::map<std::string,U64> settings{}; };
class EclipseInitializationError : public std::runtime_error { public: using std::runtime_error::runtime_error; };
struct SessionInfo { Device device; State state; bool blocked; bool pending_capture; bool reconciliation_required; };

// Owns all capture policy, session recovery state and orchestration. The CLI
// merely supplies explicitly approved parameters and renders results.
class Session {
public:
    Session(std::shared_ptr<Camera> camera, Log& log);
    ~Session();
    Session(const Session&) = delete;
    Session& operator=(const Session&) = delete;
    Device device() const;
    SessionInfo info() const;
    std::vector<Property> properties();
    Property read(const std::string&);
    double set(const std::string&, U64);
    void prepare(unsigned count);
    Result take(unsigned count,unsigned timeout);
    // Experimental guarded diagnostic primitive. Not a qualified scheduler
    // timing contract; admission checks run before any shutter command.
    PreparedDiagnostic prepare_diagnostic(unsigned count, U64 shutter);
    U64 eclipse_target(const std::string&, bool autofocus, const Property* raw=nullptr) const;
    std::map<std::string,U64> initialize_eclipse(bool autofocus, bool preserve_drive=false);
    PreparedDiagnostic prepare_production(U64 shutter, U64 iso, U64 aperture, unsigned count=1);
    bool matches_diagnostic(const PreparedDiagnostic&) const;
    Result fire_diagnostic(const PreparedDiagnostic&, unsigned timeout, U64 deadline_ns);
    Report benchmark(unsigned count,unsigned cycles,unsigned timeout,const RunObserver& = {});
    std::vector<double> benchmark_setting(const std::string&,U64,U64,unsigned cycles);
    Report scenario(bool validation,unsigned cycles,const RunObserver& = {});
    void disconnect();
    void recover(bool acknowledged);
    void recover_auto();
    std::string power();
    void watch(unsigned seconds,const std::function<void(const State&)>& = {});
    void sync_clock(bool confirmed);
    Zone zone();
    Zone sync_zone(const std::string& area,bool dst,bool confirmed);
private:
    friend class Controller;
    std::shared_ptr<Camera> camera_;
    Log& log_;
    U64 generation_=0,faults_=0;
    bool blocked_=false, closed_=false;
    std::optional<Time> uncertain_until_;
    std::string last_power_;
    std::map<std::string,U64> eclipse_settings_, lab_focus_settings_;
    std::optional<State> eclipse_session_;
    void recover_impl(bool automatic);
    std::string pending_;
    void ensure_safe();
    void verify_diagnostic_settings(const PreparedDiagnostic&);
    std::map<std::string,U64> guard_operator_focus(std::optional<U64> expected = std::nullopt, std::string* stage = nullptr);
    void log_initialization_property(const Property&, U64 expected);
    Result take_prepared(unsigned count,unsigned timeout);
    bool pending() const;
    void mark_pending(std::optional<U64> quarantine_ns = std::nullopt);
    void restore_pending_budget();
    void clear_pending();
};

class Controller {
public:
    Controller(std::unique_ptr<Provider>,std::string log_path);
    ~Controller();
    std::vector<Device> discover();
    std::string fingerprint(const Device&);
    std::optional<Credentials> saved(const Device&);
    void forget(const Device&);
    size_t connect(const Device&,const Credentials&,bool store);
    std::vector<std::pair<size_t,SessionInfo>> sessions() const;
    Session& session(size_t);
    void disconnect(size_t);
    std::vector<Run> multi(unsigned count,unsigned timeout);
    const std::string& log_path()const{return log_.path;}
    void record_error(const std::string& error){log_.write("-","error",error);}
private:
    std::unique_ptr<Provider> provider_;
    Log log_;
    std::vector<std::unique_ptr<Session>> sessions_;
};
}
