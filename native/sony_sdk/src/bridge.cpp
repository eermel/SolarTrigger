// SolarTrigger diagnostic IPC adapter. One SDK session per process.
// This is not a real-time capture scheduler. Never replay a failed request.
#include "controller.hpp"
#include <algorithm>
#include <arpa/inet.h>
#include <array>
#include <cerrno>
#include <cctype>
#include <csignal>
#include <cstdlib>
#include <ctime>
#include <fcntl.h>
#include <iomanip>
#include <iostream>
#include <limits>
#include <memory>
#include <set>
#include <sstream>
#include <sys/file.h>
#include <sys/stat.h>
#include <thread>
#include <unistd.h>

namespace {
using namespace lab;
using namespace std::chrono_literals;
constexpr size_t MAX_REQUEST=65536;
constexpr size_t MAX_RESPONSE=4*1024*1024;
class Failure : public std::runtime_error { public: using std::runtime_error::runtime_error; };
class Lock {
    int fd_=-1;
public:
    Lock(const std::string& path, int mode) {
        fd_=open(path.c_str(), O_CREAT|O_RDWR|O_CLOEXEC|O_NOFOLLOW,0600);
        struct stat st{};
        if(fd_<0 || fstat(fd_,&st) || !S_ISREG(st.st_mode) || st.st_uid!=getuid() || (st.st_mode&077) || flock(fd_,mode|LOCK_NB)) {
            if(fd_>=0)close(fd_);
            throw Failure("DEVICE_BUSY");
        }
    }
    ~Lock(){if(fd_>=0)close(fd_);}
    Lock(const Lock&)=delete;
};
// All request fields are UTF-8 bytes encoded as hex. No shell, no CLI prompts,
// no credentials in argv, stdout, stderr or the diagnostic log.
int nibble(unsigned char c){if(c>='0'&&c<='9')return c-'0';if(c>='a'&&c<='f')return c-'a'+10;if(c>='A'&&c<='F')return c-'A'+10;return -1;}
std::string unhex(const std::string& s){if(s.size()%2)throw Failure("INVALID_REQUEST");std::string out;out.reserve(s.size()/2);for(size_t i=0;i<s.size();i+=2){auto a=nibble(s[i]),b=nibble(s[i+1]);if(a<0||b<0)throw Failure("INVALID_REQUEST");char c=static_cast<char>(a*16+b);if(!c)throw Failure("INVALID_REQUEST");out+=c;}return out;}
std::string quote(const std::string& s){std::ostringstream o;o<<'"';for(unsigned char c:s){if(c=='"'||c=='\\')o<<'\\'<<static_cast<char>(c);else if(c<32 || c>=127)o<<"\\u00"<<std::hex<<std::setw(2)<<std::setfill('0')<<static_cast<unsigned>(c)<<std::dec;else o<<static_cast<char>(c);}o<<'"';return o.str();}
const char* boolean(bool b){return b?"true":"false";}
std::vector<std::string> split(const std::string& line){std::vector<std::string> out;size_t start=0;while(true){size_t end=line.find('\t',start);auto s=line.substr(start,end==std::string::npos?end:end-start);out.push_back(out.empty()?s:unhex(s));if(end==std::string::npos)break;start=end+1;if(out.size()>8)throw Failure("INVALID_REQUEST");}return out;}
U64 number(const std::string& s,U64 max){if(s.empty()||s.size()>20||!std::all_of(s.begin(),s.end(),[](char c){return c>='0'&&c<='9';}))throw Failure("INVALID_REQUEST");try{auto v=std::stoull(s);if(v>max)throw Failure("INVALID_REQUEST");return v;}catch(...){throw Failure("INVALID_REQUEST");}}
// Normalize only the SDK-reported MAC, never a transient discovery index or IP.
std::string mac(const std::string& s){std::string compact;if(s.size()==12){compact=s;}else if(s.size()==17){char sep=s[2];if(sep!=':'&&sep!='-')throw Failure("INVALID_MAC");for(size_t i=0;i<s.size();++i){if(i%3==2){if(s[i]!=sep)throw Failure("INVALID_MAC");}else compact+=s[i];}}else throw Failure("INVALID_MAC");for(auto&c:compact){if(nibble(c)<0)throw Failure("INVALID_MAC");c=static_cast<char>(std::toupper(static_cast<unsigned char>(c)));}std::string out;for(size_t i=0;i<compact.size();i+=2){if(i)out+=':';out+=compact.substr(i,2);}return out;}
std::string device_mac(const Device& d){auto i=d.id.rfind('/');if(!d.auth||i==std::string::npos)throw Failure("INVALID_MAC");return mac(d.id.substr(i+1));}
std::string ip_json(const std::string& ip){in_addr addr{};return inet_pton(AF_INET,ip.c_str(),&addr)==1 && addr.s_addr!=0 ? quote(ip):"null";}
std::string device_json(const Device& d){auto m=device_mac(d);return "{\"mac_address\":"+quote(m)+",\"model\":"+quote(d.model)+",\"transport\":\"wifi\",\"backend\":\"sony_sdk\",\"device_id\":"+quote("sony:"+m)+",\"ip_address\":"+ip_json(d.ip_address)+"}";}
std::string property_json(const Property& p){std::ostringstream o;o<<"{\"name\":"<<quote(p.name)<<",\"value\":"<<p.value<<",\"readable\":"<<boolean(p.readable)<<",\"writable\":"<<boolean(p.writable)<<",\"text\":"<<quote(p.text)<<",\"choices\":[";bool first=true;for(auto v:p.choices){if(!first)o<<',';first=false;o<<v;}o<<"]";if(!p.range.empty()){o<<",\"range\":[";first=true;for(auto v:p.range){if(!first)o<<',';first=false;o<<v;}o<<"]";}if(!p.choice_texts.empty()){o<<",\"choice_texts\":[";first=true;for(const auto& v:p.choice_texts){if(!first)o<<',';first=false;o<<quote(v);}o<<"]";}o<<"}";return o.str();}
std::string result_json(const Result& r){std::ostringstream o;o<<std::setprecision(12)<<"{\"ok\":"<<boolean(r.ok)<<",\"expected\":"<<r.expected<<",\"received\":"<<r.received<<",\"status\":"<<quote(r.status)<<",\"command_ms\":"<<r.command_ms<<",\"first_ms\":"<<r.first_ms<<",\"last_ms\":"<<r.last_ms<<",\"ready_ms\":"<<r.ready_ms<<",\"release_attempted\":"<<boolean(r.release_attempted)<<",\"release_monotonic_ns\":"<<r.release_monotonic_ns<<",\"events_ms\":[";bool first=true;for(auto v:r.events_ms){if(!first)o<<',';first=false;o<<v;}o<<"]}";return o.str();}
void credentials_valid(const Credentials& c,bool require_fp){if(c.user.empty()||c.password.empty()||c.user.size()>1024||c.password.size()>1024||c.user.find_first_of("\r\n")!=std::string::npos||c.password.find_first_of("\r\n")!=std::string::npos||(require_fp&&(c.fingerprint.empty()||c.fingerprint.size()>128)))throw Failure("INVALID_CREDENTIALS");}
class Bridge {
    // Lock ordering is common lab lock -> per-MAC lock -> SDK session.
    // Destruction is reversed, so the session closes before locks are released.
    Lock lab_lock_;
    std::unique_ptr<Lock> camera_lock_;
    Controller controller_;
    std::optional<size_t> selected_;
    bool connection_attempted_=false;
    bool properties_ready_=false;
    std::optional<PreparedDiagnostic> prepared_;
    U64 preparation_id_=0;
    U64 ip_generation_=0, ip_faults_=0;
    bool ip_valid_=false;
    std::string observed_ip_;
    Clock::time_point next_ip_probe_{};
    Session& active(){if(!selected_)throw Failure("NOT_CONNECTED");return controller_.session(*selected_);}
    static void arity(const std::vector<std::string>& a,size_t n){if(a.size()!=n)throw Failure("INVALID_REQUEST");}
    Device find(const std::string& address, bool enrollment){
        // Discovery is safe to repeat before authentication. Keep the MAC lock
        // and never retry Connect, fingerprint failures or ambiguous identities.
        const unsigned attempts = enrollment ? 4 : 1;
        for(unsigned attempt=0; attempt<attempts; ++attempt){
            std::optional<Device> found;
            for(const auto& d:controller_.discover()){
                if(!d.auth)continue;
                std::string m;try{m=device_mac(d);}catch(const Failure&){continue;}
                if(m==address){if(found)throw Failure("AMBIGUOUS_DEVICE");found=d;}
            }
            if(found)return *found;
            if(attempt+1<attempts)std::this_thread::sleep_for(750ms);
        }
        throw Failure("DEVICE_NOT_FOUND");
    }
    static std::string status_json(const SessionInfo& s){return "{\"connected\":"+std::string(boolean(s.state.connected))+",\"blocked\":"+boolean(s.blocked)+",\"network_degraded\":"+boolean(s.state.network_degraded)+",\"generation\":"+std::to_string(s.state.generation)+",\"faults\":"+std::to_string(s.state.faults)+",\"captures\":"+std::to_string(s.state.captures)+",\"pending_capture\":"+boolean(s.pending_capture)+",\"reconciliation_required\":"+boolean(s.reconciliation_required)+"}";}
    std::string status(){return status_json(active().info());}
    // One authoritative property read. No release, SET or capture is performed.
    std::string health(){
        const auto before=active().info();
        bool ready=false,idle=false;
        std::string battery="null",source="unknown",optics="[",settings="[",media="[";
        if(before.state.connected&&!before.state.network_degraded){
            auto props=active().properties();
            const std::set<std::string> lens_names={"LensModelName","LensSerialNumber","LensVersionNumber","ZoomDistance","ZoomDistanceUnitSetting","FNumber","FocusMode"};
            for(const auto& p:props)if(lens_names.count(p.name)){if(optics.size()>1)optics+=",";optics+=property_json(p);}

            for(const auto& p:props)if(p.name=="MediaSLOT1_Status"||p.name=="MediaSLOT2_Status"||p.name=="MediaSLOT3_Status"){
                if(media.size()>1)media+=",";
                media+=property_json(p);
            }
            const std::vector<std::string> setting_names={"ExposureProgramMode","ShutterType","TimeShiftShooting","FileType","RAW_FileCompressionType","StillImageStoreDestination","DriveMode","WhiteBalance","LongExposureNR","FocusMode","AFWithShutter","PreAF","IsoSensitivity","FNumber","ShutterSpeed"};
            for(const auto& name:setting_names){
                auto p=std::find_if(props.begin(),props.end(),[&](const Property& p){return p.name==name;});
                std::string target="null",value="null";
                bool readable=p!=props.end()&&p->readable;
                bool writable=readable&&p->writable;
                if(readable)value=std::to_string(p->value);
                try{target=std::to_string(active().eclipse_target(name,false,p==props.end()?nullptr:&*p));}catch(const std::exception&){}
                if(settings.size()>1)settings+=",";
                settings+="{\"name\":"+quote(name)+",\"value\":"+value+",\"target\":"+target+",\"readable\":"+boolean(readable)+",\"writable\":"+boolean(writable)+"}";
            }
            std::map<std::string,U64> values;
            for(const auto& p:props)if(p.readable)values.emplace(p.name,p.value);
            const std::set<std::string> essential={"DriveMode","ShutterSpeed","IsoSensitivity","FileType","FocusMode","StillImageStoreDestination","S1","S2","MediaSLOT1_WritingState","MediaSLOT1_ContentsInfoListUpdateTime","RecordingMedia"};
            ready=std::all_of(essential.begin(),essential.end(),[&](const std::string& n){return values.count(n)!=0;});
            idle=ready&&values.at("S1")==1&&values.at("S2")==1&&values.at("MediaSLOT1_WritingState")==1;
            auto b=values.find("BatteryRemain");if(b!=values.end()&&b->second<=100)battery=std::to_string(b->second);
            auto l=values.find("BatteryLevel");if(l!=values.end())source=power_source(l->second);
        }
        auto after=active().info();
        if(!after.state.connected||after.state.network_degraded||before.state.generation!=after.state.generation||before.state.faults!=after.state.faults||before.state.captures!=after.state.captures){ready=false;idle=false;battery="null";source="unknown";}
        properties_ready_=ready;
        // Never reuse a discovery address after a link fault.
        if(!after.state.connected||after.state.network_degraded||after.state.generation!=ip_generation_||after.state.faults!=ip_faults_)ip_valid_=false;
        if(!ip_valid_&&ready&&idle&&!prepared_&&!after.blocked&&!after.pending_capture&&!after.reconciliation_required&&Clock::now()>=next_ip_probe_){
            next_ip_probe_=Clock::now()+15s;
            try {
                const auto mac=device_mac(after.device);
                std::optional<Device> found;
                for(const auto& d:controller_.discover()){
                    if(!d.auth)continue;
                    std::string candidate;try{candidate=device_mac(d);}catch(const Failure&){continue;}
                    if(candidate!=mac||d.model!=after.device.model)continue;
                    if(found)throw Failure("AMBIGUOUS_DEVICE");
                    found=d;
                }
                const auto current=active().info();
                if(found&&current.state.connected&&!current.state.network_degraded&&current.state.generation==after.state.generation&&current.state.faults==after.state.faults&&ip_json(found->ip_address)!="null"){
                    observed_ip_=found->ip_address;ip_generation_=current.state.generation;ip_faults_=current.state.faults;ip_valid_=true;
                }
            } catch(const std::exception&){} // telemetry is best effort
        }
        const auto final=active().info();
        if(!final.state.connected||final.state.network_degraded||final.state.generation!=after.state.generation||final.state.faults!=after.state.faults||final.state.captures!=after.state.captures){
            ready=false;idle=false;battery="null";source="unknown";ip_valid_=false;properties_ready_=false;
        }
        after=final;
        const auto lens=ready&&idle ? optics+"]" : "null";
        const auto camera_settings=ready&&idle ? settings+"]" : "null";
        const auto media_properties=ready&&idle ? media+"]" : "null";
        auto ip=ip_valid_?ip_json(observed_ip_):"null";
        return "{\"session\":"+status_json(after)+",\"properties_ready\":"+boolean(ready)+",\"idle\":"+boolean(idle)+",\"ip_address\":"+ip+",\"lens_properties\":"+lens+",\"camera_settings\":"+camera_settings+",\"media_properties\":"+media_properties+",\"power\":{\"battery_percent\":"+battery+",\"external_power\":"+quote(source)+",\"charging\":null}}";
    }
    bool wait_properties(){const std::set<std::string> essential={"DriveMode","ShutterSpeed","IsoSensitivity","FileType","FocusMode","StillImageStoreDestination","S1","S2","MediaSLOT1_WritingState","MediaSLOT1_ContentsInfoListUpdateTime","RecordingMedia"};auto end=Clock::now()+8s;while(Clock::now()<end){if(!active().info().state.connected)return false;try{std::set<std::string> found;for(auto& p:active().properties())if(p.readable)found.insert(p.name);if(std::includes(found.begin(),found.end(),essential.begin(),essential.end()))return true;}catch(const std::exception&){}std::this_thread::sleep_for(100ms);}return false;}
public:
    explicit Bridge(std::unique_ptr<Provider> p):lab_lock_(state_dir()+"/lab.lock",LOCK_SH),controller_(std::move(p),state_dir()+"/bridge-"+std::to_string(std::time(nullptr))+"-"+std::to_string(getpid())){}
    std::string execute(const std::vector<std::string>& a){
        if(a.empty())throw Failure("INVALID_REQUEST");
        const auto& cmd=a[0];
        if(cmd=="hello"){
            arity(a,1);
#ifdef LAB_MOCK
            return "{\"protocol\":1,\"scope\":\"diagnostics\",\"mode\":\"mock\"}";
#else
            return "{\"protocol\":1,\"scope\":\"diagnostics\",\"mode\":\"native\"}";
#endif
        }
        if(cmd=="discover"){arity(a,1);if(selected_)throw Failure("SESSION_ACTIVE");std::string out="[";std::set<std::string> seen;for(const auto& d:controller_.discover()){if(!d.auth)continue;std::string m;try{m=device_mac(d);}catch(const Failure&){continue;}if(!seen.insert(m).second)throw Failure("AMBIGUOUS_DEVICE");if(out.size()>1)out+=",";out+=device_json(d);}return out+"]";}
        if(cmd=="register"||cmd=="connect"){
            const bool enrol=cmd=="register";arity(a,enrol?4:5);if(connection_attempted_)throw Failure("SESSION_ACTIVE");
            auto address=mac(a[1]);Credentials c{enrol?"":a[4],a[2],a[3]};credentials_valid(c,!enrol);
            auto lock=std::make_unique<Lock>(state_dir()+"/camera-"+address+".lock",LOCK_EX);
            auto d=find(address,enrol);auto fp=controller_.fingerprint(d);if(enrol)c.fingerprint=fp;else if(c.fingerprint!=fp)throw Failure("FINGERPRINT_CHANGED");
            // Do not save credentials in the lab credential store. The backend
            // is the sole registration owner and persists only after success.
            camera_lock_=std::move(lock);
            connection_attempted_=true;
            try{selected_=controller_.connect(d,c,false);}catch(const std::exception&){throw Failure("CONNECTION_FAILED");}
            const auto initial=active().info();
            ip_generation_=initial.state.generation;ip_faults_=initial.state.faults;
            observed_ip_=d.ip_address;
            ip_valid_=initial.state.connected&&!initial.state.network_degraded&&ip_generation_==1&&ip_faults_==0&&ip_json(observed_ip_)!="null";
            properties_ready_=wait_properties();
            return "{\"device\":"+device_json(d)+",\"fingerprint\":"+quote(fp)+",\"properties_ready\":"+boolean(properties_ready_)+",\"session\":"+status()+"}";
        }
        if(cmd=="status"){arity(a,1);return status();}
        if(cmd=="health"){arity(a,1);return health();}
        if(cmd=="properties"){arity(a,1);std::string out="[";for(const auto& p:active().properties()){if(out.size()>1)out+=",";out+=property_json(p);if(out.size()>MAX_RESPONSE)throw Failure("RESPONSE_TOO_LARGE");}return out+"]";}
        if(cmd=="get"){arity(a,2);return property_json(active().read(a[1]));}
        if(cmd=="set"){arity(a,3);prepared_.reset();if(!properties_ready_)throw Failure("CAMERA_NOT_READY");auto t=active().set(a[1],number(a[2],std::numeric_limits<U64>::max()));return "{\"verified_ms\":"+std::to_string(t)+"}";}
        if(cmd=="capture"){arity(a,3);prepared_.reset();if(!properties_ready_)throw Failure("CAMERA_NOT_READY");auto n=number(a[1],9);if(n!=1&&n!=3&&n!=5&&n!=9)throw Failure("INVALID_REQUEST");auto timeout=number(a[2],300);if(!timeout)throw Failure("INVALID_REQUEST");return result_json(active().take(static_cast<unsigned>(n),static_cast<unsigned>(timeout)));}
        if(cmd=="sync_camera_zone"){
            arity(a,3);
            if(prepared_||!properties_ready_)throw Failure("CAMERA_NOT_READY");
            auto before=active().info();
            if(before.blocked||before.pending_capture||before.reconciliation_required)throw Failure("CAMERA_NOT_READY");
            const auto props=active().properties();
            auto has=[&](const std::string& n){return std::any_of(props.begin(),props.end(),[&](const Property& p){return p.name==n;});};
            auto idle=[&](const std::string& n){return std::any_of(props.begin(),props.end(),[&](const Property& p){return p.name==n&&p.readable&&p.value==1;});};
            if(!idle("S1")||!idle("S2")||!idle("MediaSLOT1_WritingState"))throw Failure("CAMERA_NOT_READY");
            // Do not fall back after an ambiguous write. Only use the older
            // date-only API when timezone support is absent from the outset.
            std::string response;
            if(has("AreaTimeZoneSettingVersion")){
                auto z=active().sync_zone(a[1],number(a[2],1)==1,true);
                response="{\"method\":\"zone\",\"date\":"+quote(z.date)+",\"area\":"+quote(z.area)+",\"daylight\":"+boolean(z.daylight)+"}";
            }else if(std::any_of(props.begin(),props.end(),[](const Property& p){return p.name=="DateTime_Settings"&&p.writable;})){
                active().sync_clock(true);
                response="{\"method\":\"clock_ack\"}";
            }else throw Failure("CAMERA_TIME_SYNC_UNSUPPORTED");
            auto after=active().info();
            if(!after.state.connected||after.state.network_degraded||before.state.generation!=after.state.generation||before.state.faults!=after.state.faults||before.state.captures!=after.state.captures)throw Failure("STALE_PREPARATION");
            return response;
        }
        if(cmd=="initialize_eclipse"||cmd=="resume_eclipse"){
            arity(a,2);prepared_.reset();
            if(!properties_ready_)throw Failure("CAMERA_NOT_READY");
            std::map<std::string,U64> settings;
            try{settings=active().initialize_eclipse(number(a[1],1)==1,cmd=="resume_eclipse");}
            catch(const EclipseInitializationError& e){throw Failure(std::string("INITIALIZATION_FAILED_")+e.what());}
            std::string out="{";
            for(const auto& [name,value]:settings){if(out.size()>1)out+=",";out+=quote(name)+":"+std::to_string(value);}
            return out+"}";
        }
        if(cmd=="prepare_diagnostic"||cmd=="prepare_production"){
            const bool production=cmd=="prepare_production";
            if(production && a.size()==5)arity(a,5);else arity(a,production?4:3);prepared_.reset();
            if(!properties_ready_)throw Failure("CAMERA_NOT_READY");
            auto n=production?(a.size()==5?number(a[4],9):1):number(a[1],9);if(n!=1&&n!=3&&n!=5&&n!=7&&n!=9)throw Failure("INVALID_REQUEST");
            auto shutter=number(a[production?1:2],0xffffffffULL);
            if(preparation_id_==std::numeric_limits<U64>::max())throw Failure("SDK_OPERATION_FAILED");
            prepared_=production?active().prepare_production(shutter,number(a[2],1024000),number(a[3],65535),static_cast<unsigned>(n)):active().prepare_diagnostic(static_cast<unsigned>(n),shutter);
            ++preparation_id_;
            const auto& st=prepared_->state;
            return "{\"token\":"+std::to_string(preparation_id_)+",\"generation\":"+std::to_string(st.generation)+",\"faults\":"+std::to_string(st.faults)+",\"captures\":"+std::to_string(st.captures)+"}";
        }
        if(cmd=="fire_diagnostic"||cmd=="fire_production"||cmd=="fire_production_timed"){
            arity(a,4);auto token=number(a[1],std::numeric_limits<U64>::max());
            if(!prepared_||token!=preparation_id_||prepared_->production!=(cmd!="fire_diagnostic"))throw Failure("STALE_PREPARATION");
            auto plan=*prepared_;prepared_.reset(); // consume before any admission attempt
            auto timeout=number(a[2],300);if(!timeout)throw Failure("INVALID_REQUEST");
            auto deadline=number(a[3],std::numeric_limits<U64>::max());
            timespec now{};
            if(clock_gettime(CLOCK_MONOTONIC,&now)!=0||static_cast<U64>(now.tv_sec)*1000000000ULL+static_cast<U64>(now.tv_nsec)>=deadline)throw Failure("EXPIRED");
            if(!active().matches_diagnostic(plan))throw Failure("STALE_PREPARATION");
            return result_json(active().fire_diagnostic(plan,static_cast<unsigned>(timeout),deadline));
        }
        if(cmd=="discard_diagnostic"||cmd=="discard_production"){arity(a,2);auto token=number(a[1],std::numeric_limits<U64>::max());if(prepared_&&token==preparation_id_&&prepared_->production==(cmd=="discard_production"))prepared_.reset();return "null";}
        if(cmd=="power"){arity(a,1);return "{\"status\":"+quote(active().power())+"}";}
        if(cmd=="recover_auto"){arity(a,1);prepared_.reset();active().recover_auto();return status();}
        if(cmd=="quit"){arity(a,1);return "null";}
        throw Failure("UNKNOWN_OPERATION");
    }
};
// Buffered read of newline-framed requests; never accumulate unbounded input.
bool read_line(int fd,std::string& buffer,std::string& line){while(true){auto n=buffer.find('\n');if(n!=std::string::npos){if(n>MAX_REQUEST)return false;line=buffer.substr(0,n);buffer.erase(0,n+1);return true;}if(buffer.size()>MAX_REQUEST)return false;std::array<char,4096> b{};auto count=read(fd,b.data(),b.size());if(count<0&&errno==EINTR)continue;if(count<=0)return false;buffer.append(b.data(),static_cast<size_t>(count));}}
bool write_line(int fd,const std::string& s){if(s.size()>MAX_RESPONSE)return false;std::string line=s+'\n';size_t off=0;while(off<line.size()){auto n=write(fd,line.data()+off,line.size()-off);if(n<0&&errno==EINTR)continue;if(n<=0)return false;off+=static_cast<size_t>(n);}return true;}
}
int main(int argc,char** argv){
    umask(077);std::signal(SIGPIPE,SIG_IGN);
    if(argc!=3)return 2;
    try{
        int fd=static_cast<int>(number(argv[1],std::numeric_limits<int>::max()));
        auto parent=static_cast<pid_t>(number(argv[2],std::numeric_limits<int>::max()));
        if(fd<3||parent<=1||getppid()!=parent)return 2;
        // Follow the parent process, not the thread that launched us.
        std::thread([parent]{while(getppid()==parent)std::this_thread::sleep_for(250ms);_exit(3);}).detach();
#ifdef LAB_MOCK
        auto provider=make_mock_network();
#else
        auto provider=make_sony();
#endif
        Bridge bridge(std::move(provider));std::string buffer,line;
        while(read_line(fd,buffer,line)){
            bool quit=false;std::string response;
            try{auto args=split(line);auto result=bridge.execute(args);quit=args[0]=="quit";response="{\"ok\":true,\"result\":"+result+"}";}
            catch(const Failure& e){response="{\"ok\":false,\"error\":"+quote(e.what())+"}";}
            catch(const std::exception&){response="{\"ok\":false,\"error\":\"SDK_OPERATION_FAILED\"}";}
            // Never relay arbitrary exception messages (may contain credentials).
            if(!write_line(fd,response)||quit)break;
        }
        return 0;
    }catch(...){return 1;}
}
