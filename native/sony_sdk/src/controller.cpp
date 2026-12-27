#include "controller.hpp"
#include <algorithm>
#include <array>
#include <cerrno>
#include <ctime>
#include <fcntl.h>
#include <future>
#include <fstream>
#include <limits>
#include <iomanip>
#include <set>
#include <sstream>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>

namespace lab {
using namespace std::chrono_literals;
namespace {
const std::set<std::string> allowed={
    "IsoSensitivity", "ShutterSpeed", "FNumber", "FocusMode", "ShutterType",
    "FileType", "StillImageStoreDestination", "DriveMode", "ExposureProgramMode",
    "BracketOrder", "LongExposureNR", "WhiteBalance", "ImageStabilizationSteadyShot",
    "SilentMode", "AFWithShutter", "PreAF", "ExposureStep", "RAW_FileCompressionType", "TimeShiftShooting"
};
bool same_session(const State& expected, const State& actual){
    return actual.connected && !actual.network_degraded &&
        expected.generation==actual.generation && expected.faults==actual.faults &&
        expected.captures==actual.captures;
}
U64 monotonic_ns(){
    timespec t{};
    if(clock_gettime(CLOCK_MONOTONIC,&t)!=0)throw std::runtime_error("monotonic clock unavailable");
    return static_cast<U64>(t.tv_sec)*1000000000ULL+static_cast<U64>(t.tv_nsec);
}
std::string boot_id(){
    std::ifstream input("/proc/sys/kernel/random/boot_id");
    std::string id;
    if(!(input>>id)||id.size()!=36||id.find_first_not_of("0123456789abcdef-")!=std::string::npos)return {};
    return id;
}
void check_start_deadline(U64 deadline_ns){
    // Linux CLOCK_MONOTONIC is the clock used by Python time.monotonic_ns().
    if(monotonic_ns()>=deadline_ns)throw std::runtime_error("start deadline expired");
}
void check_timeout(unsigned timeout){if(timeout<1||timeout>300)throw std::runtime_error("timeout range: 1..300 seconds");}
void check_cycles(unsigned count,unsigned max){if(!count||count>max)throw std::runtime_error("cycle count out of range");}
std::string marker_path(const std::string& id){
    std::ostringstream s;s<<state_dir()<<"/pending-";
    for(unsigned char c:id)s<<std::hex<<std::setw(2)<<std::setfill('0')<<static_cast<unsigned>(c);
    return s.str();
}
void sync_parent(){
    const auto path=state_dir();
    int fd=open(path.c_str(),O_RDONLY|O_DIRECTORY|O_CLOEXEC);
    if(fd<0)throw std::runtime_error("cannot open state directory for fsync");
    int rc=fsync(fd);close(fd);
    if(rc)throw std::runtime_error("cannot fsync state directory");
}
}
Session::Session(std::shared_ptr<Camera> c,Log& log):camera_(std::move(c)),log_(log),pending_(marker_path(camera_->device().id)){
    auto s=camera_->state();generation_=s.generation;faults_=s.faults;blocked_=!s.connected||s.network_degraded||pending();
    if(pending())restore_pending_budget();
}
Session::~Session(){try{disconnect();}catch(...){}}
Device Session::device()const{return camera_->device();}
SessionInfo Session::info()const{
    auto st=camera_->state();const bool has_pending=pending();return {device(),st,blocked_||!st.connected||st.network_degraded||st.generation!=generation_||st.faults!=faults_||has_pending,has_pending,has_pending&&!uncertain_until_};
}
bool Session::pending()const{
    struct stat st{};if(lstat(pending_.c_str(),&st)==0)return true;
    if(errno==ENOENT)return false;
    throw std::runtime_error("cannot inspect pending capture marker");
}
void Session::restore_pending_budget(){
    // Old, malformed, cross-boot or unbounded markers stay manual-only.
    // Never use wall time (GPS/NTP may have stepped it since admission).
    int fd=open(pending_.c_str(),O_RDONLY|O_NOFOLLOW|O_CLOEXEC|O_NONBLOCK);
    if(fd<0)return;
    char buf[256]{};struct stat st{};
    auto n=(fstat(fd,&st)==0&&S_ISREG(st.st_mode))?::read(fd,buf,sizeof(buf)-1):-1;
    close(fd);
    if(n<=0||n==static_cast<ssize_t>(sizeof(buf)-1)||buf[n-1]!='\n')return;
    std::istringstream input(std::string(buf,static_cast<std::size_t>(n)));
    std::string version,id,number,extra;
    if(!(input>>version>>id>>number)||input>>extra||version!="production-v2"||
       id.empty()||id!=boot_id()||number.empty()||number.find_first_not_of("0123456789")!=std::string::npos)return;
    try{
        auto quarantine=static_cast<U64>(std::stoull(number));auto now=monotonic_ns();
        if(!quarantine||(quarantine>now&&quarantine-now>3615ULL*1000000000ULL))return;
        auto remaining=quarantine>now?quarantine-now:0;
        // Round up to milliseconds so quarantine never expires early.
        uncertain_until_=Clock::now()+std::chrono::milliseconds((remaining+999999)/1000000);
    }catch(const std::exception&){/* fail closed */}
}
void Session::mark_pending(std::optional<U64> quarantine_ns){
    int fd=open(pending_.c_str(),O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC,0600);
    if(fd<0)throw std::runtime_error("cannot create pending capture marker (previous capture or another process may be active)");
    auto id=boot_id();
    auto data=quarantine_ns&&!id.empty()?"production-v2 "+id+" "+std::to_string(*quarantine_ns)+"\n":utc_now()+" pending capture\n";
    auto n=write(fd,data.data(),data.size());bool ok=n==static_cast<ssize_t>(data.size())&&fsync(fd)==0;
    ok=close(fd)==0&&ok;if(!ok)throw std::runtime_error("cannot persist pending capture marker");
    sync_parent();
}
void Session::clear_pending(){if(unlink(pending_.c_str())!=0&&errno!=ENOENT)throw std::runtime_error("cannot clear pending capture marker");sync_parent();}
void Session::ensure_safe(){
    auto s=camera_->state();if(!s.connected||s.network_degraded||s.generation!=generation_||s.faults!=faults_||pending())blocked_=true;
    if(blocked_&&s.connected&&!s.network_degraded&&!pending())recover_auto();
    if(blocked_)throw std::runtime_error("session blocked: run recover or recover-auto when network is healthy");
    if(interrupted.load())throw std::runtime_error("operator interrupted");
}
std::vector<Property> Session::properties(){return camera_->properties();}
Property Session::read(const std::string& name){return property(*camera_,name);}
double Session::set(const std::string& name,U64 value){
    ensure_safe();if(!allowed.count(name))throw std::runtime_error("property outside v0.2 safe write allowlist");
    try{auto t=set_verified(*camera_,name,value);log_.write(device().id,"set",name+"="+std::to_string(value)+" verified_ms="+std::to_string(t));return t;}
    catch(...){blocked_=true;throw;}
}
void Session::prepare(unsigned count){
    ensure_safe();drive(count);
    try{
        lab_focus_settings_=guard_operator_focus();
        set("FileType",2);set("StillImageStoreDestination",2);set("DriveMode",drive(count));
        log_.write(device().id,"prepare",std::to_string(count));
    }
    catch(...){blocked_=true;throw;}
}
Result Session::take_prepared(unsigned count,unsigned timeout){
    ensure_safe();check_timeout(timeout);drive(count);
    try{
        auto budget=capture_budget(get(*camera_,"ShutterSpeed"),count,timeout);
        mark_pending();
        uncertain_until_=Clock::now()+budget+5s;
        log_.write(device().id,"capture-budget",std::to_string(budget.count())+" ms");
        auto admit=[&](const State&){
            for(const auto& [name,value]:lab_focus_settings_)
                if(get(*camera_,name)!=value)throw std::runtime_error("focus setting changed: "+name);
        };
        auto r=capture(*camera_,count,budget,400ms,admit,true,lab_focus_settings_.at("FocusMode"));
        log_.capture(device().id,r);
        if(r.ok){clear_pending();uncertain_until_.reset();}else blocked_=true;
        return r;
    }catch(...){blocked_=true;throw;}
}
Result Session::take(unsigned count,unsigned timeout){check_timeout(timeout);prepare(count);return take_prepared(count,timeout);}
void Session::verify_diagnostic_settings(const PreparedDiagnostic& plan){
    // One authoritative read; do not silently substitute an exposure or card.
    std::map<std::string,U64> values;
    for(const auto& p:camera_->properties())if(p.readable)values.emplace(p.name,p.value);
    std::map<std::string,U64> required={
        {"DriveMode",drive(plan.count)},{"ShutterSpeed",plan.shutter},{"IsoSensitivity",plan.iso},
        {"FocusMode",1},{"FileType",2},{"StillImageStoreDestination",2},
        {"RecordingMedia",1},{"S1",1},{"S2",1},{"MediaSLOT1_WritingState",1}
    };
    if(plan.production){
        required["ExposureProgramMode"]=camera_->manual_exposure_mode();
        required["WhiteBalance"]=camera_->daylight_white_balance();
        if(plan.aperture)required["FNumber"]=plan.aperture;
    }
    for(const auto& [name,value]:plan.settings)required[name]=value;
    for(const auto& [name,value]:required){
        auto it=values.find(name);
        if(it==values.end()||it->second!=value)throw std::runtime_error("diagnostic setting mismatch: "+name);
    }
}
void Session::log_initialization_property(const Property& p,U64 expected){
    // Only fixed property names, numeric values and capability flags. Never
    // log provider strings or arbitrary SDK exception text.
    std::string choices;
    for(auto value:p.choices)choices+=std::to_string(value)+",";
    log_.write(device().id,"initialize-check",p.name+" current="+std::to_string(p.value)+
        " expected="+std::to_string(expected)+" readable="+std::to_string(p.readable)+
        " writable="+std::to_string(p.writable)+" choices="+choices);
}
std::map<std::string,U64> Session::guard_operator_focus(std::optional<U64> expected,std::string* stage){
    // The operator owns the focus position and camera focus mode. Never switch
    // mode, send AF commands, or move an external focuser in a capture path.
    if(stage)*stage="FocusMode";
    auto mode=read("FocusMode");
    if(stage)log_initialization_property(mode,expected.value_or(mode.value));
    if(!mode.readable||(mode.value!=1&&mode.value!=2)||(expected&&mode.value!=*expected))
        throw std::runtime_error("operator must set camera focus mode to MF or the selected AF-S");
    std::map<std::string,U64> verified{{"FocusMode",mode.value}};
    auto off=[&](const std::string& name){
        if(stage)*stage=name;
        auto props=camera_->properties();
        auto p=std::find_if(props.begin(),props.end(),[&](const Property& p){return p.name==name&&p.readable;});
        if(p==props.end()){
            if(mode.value==2)throw std::runtime_error("cannot verify autofocus disabled: "+name);
            return;
        }
        // In MF the SDK may expose an inactive, non-writable preference.
        // MF already inhibits autofocus; require OFF whenever AF-S is active.
        const U64 value=eclipse_target(name,mode.value==2);
        if(stage)log_initialization_property(*p,value);
        if(p->value!=value){
            if(!p->writable&&mode.value==1)return;
            set(name,value);
        }
        verified[name]=value;
    };
    off("AFWithShutter");
    off("PreAF");
    return verified;
}
PreparedDiagnostic Session::prepare_diagnostic(unsigned count,U64 shutter){
    // A prepared operation is bound to the exact SDK generation and fault
    // counters. Never allow the legacy automatic recovery to validate a stale
    // preparation across a disconnect/reconnect.
    drive(count);capture_budget(shutter,count,30);
    auto before=info();
    if(before.blocked)throw std::runtime_error("session blocked");
    try{
        set("IsoSensitivity",100);
        set("ShutterSpeed",shutter);
        auto settings=eclipse_settings_.empty()?guard_operator_focus():eclipse_settings_;
        set("FileType",2);
        set("StillImageStoreDestination",2);
        set("DriveMode",drive(count));
        PreparedDiagnostic plan{before.state,count,shutter,100,0,false,settings};
        verify_diagnostic_settings(plan);
        auto after=info();
        if(after.blocked||!same_session(before.state,after.state))
            throw std::runtime_error("session changed during preparation");
        plan.state=after.state;return plan;
    }catch(...){blocked_=true;throw;}
}
U64 Session::eclipse_target(const std::string& name,bool autofocus,const Property* raw) const{
    if(name=="FocusMode")return autofocus?2:1;
    if(name=="PreAF")return camera_->pre_af_off();
    if(name=="ExposureProgramMode")return camera_->manual_exposure_mode();
    if(name=="WhiteBalance")return camera_->daylight_white_balance();
    if(name=="DriveMode")return drive(1);
    if(name=="ShutterType")return 3;
    if(name=="FileType"||name=="StillImageStoreDestination")return 2;
    if(name=="AFWithShutter"||name=="TimeShiftShooting"||name=="LongExposureNR")return 1;
    if(name=="RAW_FileCompressionType"&&raw&&raw->readable){
        for(U64 v:{5ULL,2ULL,0ULL}){
            if(raw->choices.empty()? raw->value==v : std::find(raw->choices.begin(),raw->choices.end(),v)!=raw->choices.end())return v;
        }
    }
    throw std::runtime_error("eclipse target unavailable: "+name);
}
std::map<std::string,U64> Session::initialize_eclipse(bool autofocus,bool preserve_drive){
    // Numeric enumerations checked against the installed SDK in sony.cpp.
    std::string stage="Session";
    try{
        auto before=info();
        if(before.blocked)throw std::runtime_error("session blocked");
        eclipse_settings_.clear();eclipse_session_.reset();
        std::map<std::string,U64> required;
        auto ensure=[&](const std::string& name,U64 value){
            stage=name;
            auto p=read(name);
            log_initialization_property(p,value);
            if(!p.readable)throw std::runtime_error("property not readable: "+name);
            if(p.value!=value)set(name,value);
            required[name]=value;
        };
        auto optional_property=[&](const std::string& name){
            stage=name;
            for(const auto& p:camera_->properties())if(p.name==name&&p.readable)return true;
            return false;
        };
        required=guard_operator_focus(eclipse_target("FocusMode",autofocus),&stage);
        stage="ExposureProgramMode";
        ensure("ExposureProgramMode",eclipse_target("ExposureProgramMode",autofocus));
        // Disable pre-capture before changing drive mode. Certain cameras
        // only allow TimeShift changes while continuous shooting is selected.
        const auto model=device().model;
        const bool time_shift_model=model=="ILCE-7M5"||model=="ILCE-1M2"||model=="ILCE-9M3";
        if(time_shift_model||optional_property("TimeShiftShooting"))ensure("TimeShiftShooting",eclipse_target("TimeShiftShooting",autofocus));
        // Long-exposure NR is unavailable with electronic shutter on A7 V;
        // disable it first if currently accessible.
        if(optional_property("LongExposureNR")){
            auto nr=read("LongExposureNR");
            if(nr.writable||nr.value==1)ensure("LongExposureNR",eclipse_target("LongExposureNR",autofocus));
        }
        ensure("ShutterType",eclipse_target("ShutterType",autofocus));
        // On resume the last native bracket may already be correct. Drive
        // is not a fixed eclipse setting; the next guarded SET owns it.
        if(!preserve_drive)ensure("DriveMode",eclipse_target("DriveMode",autofocus));
        required.erase("DriveMode"); // drive varies per exposure
        stage="WhiteBalance";
        ensure("WhiteBalance",eclipse_target("WhiteBalance",autofocus));
        ensure("FileType",eclipse_target("FileType",autofocus));
        ensure("StillImageStoreDestination",eclipse_target("StillImageStoreDestination",autofocus));
        stage="RAW_FileCompressionType";
        auto raw=read("RAW_FileCompressionType");
        log_initialization_property(raw,raw.value);
        if(!raw.readable)throw std::runtime_error("RAW compression unavailable");
        // Full resolution lossless L / lossless / uncompressed only.
        ensure("RAW_FileCompressionType",eclipse_target("RAW_FileCompressionType",autofocus,&raw));
        // Read everything again, not just the individual write responses.
        stage="Readback";
        auto props=camera_->properties();
        if(preserve_drive){
            // A few shooting modes restrict exposure capabilities. If this
            // prevents discovering a usable shutter/ISO/drive grid, leave
            // that mode once, only when necessary. The next SET still owns
            // the actual exposure and native bracket.
            auto prop=[&](const std::string& name){
                return std::find_if(props.begin(),props.end(),[&](const Property& p){return p.name==name;});
            };
            auto usable=[&](const std::string& name){
                auto p=prop(name);
                return p!=props.end()&&p->readable&&p->writable&&!p->choices.empty();
            };
            auto mode=prop("DriveMode"), iris=prop("FNumber");
            bool need_single=!usable("IsoSensitivity")||!usable("ShutterSpeed")||!usable("DriveMode")||
                (iris!=props.end()&&iris->readable&&iris->value!=0&&!usable("FNumber"));
            if(mode!=props.end()&&mode->readable&&mode->value!=drive(1)&&need_single){
                ensure("DriveMode",eclipse_target("DriveMode",autofocus));
                required.erase("DriveMode");
                props=camera_->properties();
            }
        }
        for(const auto& [name,value]:required){
            stage=name;
            auto p=std::find_if(props.begin(),props.end(),[&](const Property& p){return p.name==name&&p.readable;});
            if(name=="LongExposureNR"&&p==props.end())continue; // unavailable under electronic shutter
            if(p==props.end()||p->value!=value)throw std::runtime_error("initialization mismatch: "+name);
        }
        if(!optional_property("LongExposureNR"))required.erase("LongExposureNR");
        stage="Session";
        auto after=info();
        if(after.blocked||!same_session(before.state,after.state))throw std::runtime_error("session changed during initialization");
        eclipse_settings_=required;eclipse_session_=after.state;
        log_.write(device().id,preserve_drive?"resume-eclipse":"initialize-eclipse",autofocus?"AF-S":"MF");
        return required;
    }catch(...){
        blocked_=true;
        log_.write(device().id,"initialize-failed",stage);
        throw EclipseInitializationError(stage);
    }
}
PreparedDiagnostic Session::prepare_production(U64 shutter,U64 iso,U64 aperture,unsigned count){
    // Native continuous bracket, 1 EV. The guarded admission is unchanged.
    capture_budget(shutter,count,30);
    if(!iso||iso>1024000||aperture>65535)throw std::runtime_error("invalid exposure settings");
    auto before=info();
    if(before.blocked)throw std::runtime_error("session blocked");
    if(eclipse_session_ && (eclipse_session_->generation!=before.state.generation || eclipse_session_->faults!=before.state.faults))throw std::runtime_error("eclipse initialization stale");
    PreparedDiagnostic plan{before.state,count,shutter,iso,aperture,true,eclipse_settings_};
    try{
        auto ensure_setting=[&](const std::string& name,U64 value){
            auto p=read(name);
            if(!p.readable)throw std::runtime_error("property not readable: "+name);
            if(p.value!=value)set(name,value);
        };
        ensure_setting("ExposureProgramMode",camera_->manual_exposure_mode());
        ensure_setting("WhiteBalance",camera_->daylight_white_balance());
        if(eclipse_settings_.empty())plan.settings=guard_operator_focus();
        ensure_setting("FileType",2);
        ensure_setting("StillImageStoreDestination",2);
        // Change exposure in the currently selected bracket mode if the SDK
        // advertises writability. If not, leave bracket mode before writing.
        // Never retry an ambiguous write or a capture.
        auto ensure_exposure=[&](const std::string& name,U64 value){
            auto p=read(name);
            if(!p.readable)throw std::runtime_error("property not readable: "+name);
            if(p.value==value)return;
            if(!p.writable && get(*camera_,"DriveMode")!=drive(1))
                ensure_setting("DriveMode",drive(1));
            ensure_setting(name,value);
        };
        if(count==1)ensure_setting("DriveMode",drive(1));
        ensure_exposure("IsoSensitivity",iso);
        ensure_exposure("ShutterSpeed",shutter);
        if(aperture)ensure_exposure("FNumber",aperture);
        ensure_setting("DriveMode",drive(count));
        verify_diagnostic_settings(plan);
        auto after=info();
        if(after.blocked||!same_session(before.state,after.state))
            throw std::runtime_error("session changed during preparation");
        plan.state=after.state;return plan;
    }catch(...){blocked_=true;throw;}
}
bool Session::matches_diagnostic(const PreparedDiagnostic& plan)const{
    const auto now=info();
    return !now.blocked&&same_session(plan.state,now.state);
}
Result Session::fire_diagnostic(const PreparedDiagnostic& plan,unsigned timeout,U64 deadline_ns){
    check_timeout(timeout);check_start_deadline(deadline_ns);
    // SET has finished. A production FIRE request has no reason to admit a
    // release more than five seconds later, even in a long partial phase.
    if(plan.production)deadline_ns=std::min(deadline_ns,monotonic_ns()+static_cast<U64>(5000000000ULL));
    if(!matches_diagnostic(plan))throw std::runtime_error("stale preparation");
    const auto budget=capture_budget(plan.shutter,plan.count,timeout);
    bool marked=false;
    try{
        // Unlike the historical lab capture, the pending marker is created
        // only after the final settings/readiness/generation checks. It is
        // durable before release; a crash between marker and release is
        // conservatively quarantined.
        auto admit=[&](const State& baseline){
            if(!same_session(plan.state,baseline)||!matches_diagnostic(plan))
                throw std::runtime_error("stale preparation");
            check_start_deadline(deadline_ns);
            verify_diagnostic_settings(plan);
            if(!matches_diagnostic(plan))throw std::runtime_error("session changed before release");
            check_start_deadline(deadline_ns);
            // Persist the latest possible release plus the full native
            // capture budget and quarantine margin *before* admitting PHOTO.
            // Same-boot process recovery may reconcile future slots only;
            // a legacy diagnostic or cross-boot marker remains manual-only.
            if(plan.production){
                auto quarantine=deadline_ns+static_cast<U64>(budget.count())*1000000ULL+5000000000ULL;
                mark_pending(quarantine);marked=true;
                auto now=monotonic_ns();
                uncertain_until_=Clock::now()+std::chrono::milliseconds((quarantine>now?quarantine-now+999999:0)/1000000);
            }else{
                mark_pending();marked=true;
                uncertain_until_=Clock::now()+budget+5s;
            }
            if(!same_session(plan.state,camera_->state()))throw std::runtime_error("session changed before release");
            check_start_deadline(deadline_ns);
        };
        auto focus=plan.settings.find("FocusMode");
        auto r=capture(*camera_,plan.count,budget,400ms,admit,!plan.production,focus==plan.settings.end()?1:focus->second,deadline_ns);
        log_.capture(device().id,r);
        if(r.ok || (marked&&!r.release_attempted)){
            clear_pending();uncertain_until_.reset();
        }
        if(!r.ok)blocked_=true;
        return r;
    }catch(...){blocked_=true;throw;}
}

Report Session::benchmark(unsigned count,unsigned cycles,unsigned timeout,const RunObserver& observer){
    check_cycles(cycles,1000);check_timeout(timeout);prepare(count);Report report;report.requested=count*cycles;
    auto shutter=get(*camera_,"ShutterSpeed");
    for(unsigned i=0;i<cycles&&!interrupted.load();++i){
        auto r=take_prepared(count,timeout);report.received+=r.received;if(r.ok)report.completed+=count;
        report.runs.push_back({device(),count,shutter,r});if(observer)observer(report.runs.back());if(!r.ok)break;
    }return report;
}
std::vector<double> Session::benchmark_setting(const std::string& name,U64 a,U64 b,unsigned cycles){
    check_cycles(cycles,1000);if(a==b)throw std::runtime_error("choose two distinct values");
    set(name,b);std::vector<double> result;result.reserve(cycles*2);
    for(unsigned i=0;i<cycles&&!interrupted.load();++i){result.push_back(set(name,a));result.push_back(set(name,b));}
    return result;
}
Report Session::scenario(bool validation,unsigned cycles,const RunObserver& observer){
    check_cycles(cycles,100);if(validation&&cycles!=1)throw std::runtime_error("validation is a single 21-image sequence");
    Report report;report.requested=(validation?21u:27u)*cycles;set("IsoSensitivity",100);
    if(!validation){report.setting_samples["ISO"]=benchmark_setting("IsoSensitivity",100,200,cycles);set("IsoSensitivity",100);report.setting_samples["ShutterSpeed"]=benchmark_setting("ShutterSpeed",65661,66536,cycles);}
    const std::vector<std::pair<unsigned,U64>> sequence=validation?
      std::vector<std::pair<unsigned,U64>>{{1,65661},{3,65661},{5,65661},{3,66536},{9,65540}}:
      std::vector<std::pair<unsigned,U64>>{{1,65661},{3,65661},{5,65661},{9,65661},{9,65540}};
    for(unsigned i=0;i<cycles&&!interrupted.load();++i){
        for(auto [n,shutter]:sequence){
            if(interrupted.load())return report;
            set("ShutterSpeed",shutter);prepare(n);auto r=take_prepared(n,30);
            report.received+=r.received;if(r.ok)report.completed+=n;
            report.runs.push_back({device(),n,shutter,r});if(observer)observer(report.runs.back());if(!r.ok)return report;
        }
    }return report;
}
void Session::disconnect(){if(camera_&&!closed_){closed_=true;camera_->disconnect();log_.write(device().id,"disconnected","");}}
void Session::recover(bool acknowledged){
    if(!acknowledged)throw std::runtime_error("operator acknowledgement required");
    recover_impl(false);
}
void Session::recover_auto(){recover_impl(true);}
void Session::recover_impl(bool automatic){
    // An inherited marker without a validated same-boot production budget
    // has unknown timing and cannot be automatically reconciled.
    if(automatic&&pending()&&!uncertain_until_)throw std::runtime_error("inherited uncertain capture: manual reconciliation required");
    if(automatic&&uncertain_until_&&Clock::now()<*uncertain_until_)throw std::runtime_error("capture quarantine active; retry recovery after budget expires");
    blocked_=true;auto st=camera_->state();if(!st.connected||st.network_degraded)throw std::runtime_error("camera not connected; wait for SDK reconnection or disconnect/reconnect explicitly");
    camera_->release(false);auto deadline=Clock::now()+5s;std::optional<Time> stable;
    while(Clock::now()<deadline){
        if(interrupted.load())throw std::runtime_error("interrupted");
        auto now=camera_->state();
        if(!now.connected||now.network_degraded||now.generation!=st.generation||now.faults!=st.faults||now.captures!=st.captures)throw std::runtime_error("camera changed during recovery");
        bool idle=get(*camera_,"S1")==1&&get(*camera_,"S2")==1&&get(*camera_,"MediaSLOT1_WritingState")==1;
        if(idle){if(!stable)stable=Clock::now();if(Clock::now()-*stable>=1s){auto final=camera_->state();if(!final.connected||final.network_degraded||final.generation!=st.generation||final.faults!=st.faults||final.captures!=st.captures)throw std::runtime_error("camera changed during final recovery readback");log_.write(device().id,"recover",pending()?"previous outcome remains UNCERTAIN; no replay":"idle session recovered");clear_pending();uncertain_until_.reset();generation_=final.generation;faults_=final.faults;blocked_=false;return;}}
        else stable.reset();
        std::this_thread::sleep_for(50ms);
    }throw std::runtime_error("camera did not return to idle");
}
std::string Session::power(){
 auto props=camera_->properties();std::string source="unknown",percent="unknown";
 for(auto& p:props)if(p.readable){if(p.name=="BatteryLevel")source=power_source(p.value);if(p.name=="BatteryRemain"&&p.value<=100)percent=std::to_string(p.value);}
 if(source!=last_power_){log_.write(device().id,"power-source",source);last_power_=source;}
 return "battery_percent="+percent+" external_power="+source+" charging=unknown";
}
void Session::watch(unsigned seconds,const std::function<void(const State&)>& observer){
    if(!seconds||seconds>600)throw std::runtime_error("watch range: 1..600 seconds");
    auto until=Clock::now()+std::chrono::seconds(seconds);auto prev=camera_->state();auto next_probe=Clock::now();
    while(Clock::now()<until&&!interrupted.load()){
        auto now=camera_->state();if(now.generation!=prev.generation||now.connected!=prev.connected||now.faults!=prev.faults||now.network_degraded!=prev.network_degraded){blocked_=true;log_.write(device().id,"watch","connected="+std::to_string(now.connected)+" generation="+std::to_string(now.generation)+" faults="+std::to_string(now.faults));if(observer)observer(now);prev=now;}
        if(now.connected&&!now.network_degraded&&Clock::now()>=next_probe){next_probe=Clock::now()+1s;try{if(info().blocked)recover_auto();power();}catch(const std::exception&){/* remain blocked; next observation retries */}}
        std::this_thread::sleep_for(100ms);
    }
}
void Session::sync_clock(bool confirmed){
    ensure_safe();if(!confirmed)throw std::runtime_error("operator must confirm the host clock source and timezone");
    try{auto epoch=std::time(nullptr);if(epoch<1577836800)throw std::runtime_error("host date invalid");camera_->sync_date(static_cast<U64>(epoch));log_.write(device().id,"sync-clock","SDK OK; clock and EXIF not independently verified");}
    catch(...){blocked_=true;throw;}
}
Zone Session::zone(){ensure_safe();return camera_->read_zone();}
Zone Session::sync_zone(const std::string& area,bool dst,bool confirmed){
    ensure_safe();if(!confirmed)throw std::runtime_error("operator must confirm host UTC source");
    try{auto z=local_zone(area,dst);camera_->set_zone(z);auto actual=camera_->read_zone();log_.write(device().id,"sync-zone","area="+actual.area+" daylight="+std::to_string(actual.daylight));return actual;}
    catch(...){blocked_=true;throw;}
}
Controller::Controller(std::unique_ptr<Provider> p,std::string path):provider_(std::move(p)),log_(path){}
Controller::~Controller(){for(auto&s:sessions_)if(s){try{s->disconnect();}catch(const std::exception&e){try{log_.write(s->device().id,"disconnect-error",e.what());}catch(...){}}}}
std::vector<Device> Controller::discover(){auto out=provider_->discover();log_.write("-","discover",std::to_string(out.size()));return out;}
std::string Controller::fingerprint(const Device& d){return provider_->fingerprint(d);}
std::optional<Credentials> Controller::saved(const Device& d){return load_credentials(d.id);}
void Controller::forget(const Device& d){forget_credentials(d.id);}
size_t Controller::connect(const Device& d,const Credentials& auth,bool store){
    for(auto& s:sessions_)if(s&&s->device().id==d.id)throw std::runtime_error("session already exists");
    if(d.auth){if(auth.user.empty()||auth.password.empty()||auth.fingerprint.empty())throw std::runtime_error("authentication required");if(provider_->fingerprint(d)!=auth.fingerprint)throw std::runtime_error("fingerprint mismatch; connection refused");}
    auto cam=provider_->connect(d,auth);if(!cam->state().connected)throw std::runtime_error("connection not established");
    auto session=std::make_unique<Session>(cam,log_);sessions_.push_back(std::move(session));log_.write(d.id,"connected",d.transport);
    // Credential persistence is separate from authentication: never save a rejected login.
    if(d.auth&&store){try{save_credentials(d.id,auth);}catch(const std::exception&e){log_.write(d.id,"credential-save-failed",e.what());}}
    return sessions_.size()-1;
}
std::vector<std::pair<size_t,SessionInfo>> Controller::sessions()const{std::vector<std::pair<size_t,SessionInfo>> result;for(size_t i=0;i<sessions_.size();++i)if(sessions_[i])result.emplace_back(i,sessions_[i]->info());return result;}
Session& Controller::session(size_t i){if(i>=sessions_.size()||!sessions_[i])throw std::runtime_error("session missing or closed");return *sessions_[i];}
void Controller::disconnect(size_t i){auto& s=session(i);s.disconnect();sessions_[i].reset();}
std::vector<Run> Controller::multi(unsigned count,unsigned timeout){
    drive(count);check_timeout(timeout);std::vector<Session*> active;for(auto& s:sessions_)if(s){s->ensure_safe();active.push_back(s.get());}
    if(active.size()<2)throw std::runtime_error("connect at least two cameras");
    std::vector<U64> shutters;for(auto* s:active){s->prepare(count);shutters.push_back(s->read("ShutterSpeed").value);}
    std::promise<void> start;auto gate=start.get_future().share();std::vector<std::future<Result>> jobs;
    try{for(auto* s:active)jobs.push_back(std::async(std::launch::async,[s,gate,count,timeout]{gate.wait();return s->take_prepared(count,timeout);}));}
    catch(...){interrupted.store(true);start.set_value();for(auto& j:jobs)j.wait();throw;}
    start.set_value();std::vector<Run> out;
    for(size_t i=0;i<jobs.size();++i){Result r;try{r=jobs[i].get();}catch(const std::exception&e){r.expected=count;r.status=std::string("UNCERTAIN: ")+e.what();}out.push_back({active[i]->device(),count,shutters[i],r});}
    return out;
}
}
