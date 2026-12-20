#include "lab.hpp"
#include "controller.hpp"
#include <algorithm>
#include <array>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <csignal>
#include <future>
#include <iomanip>
#include <iostream>
#include <limits>
#include <set>
#include <sstream>
#include <thread>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/file.h>
#include <fcntl.h>
namespace {
using namespace lab;
using namespace std::chrono_literals;
struct ProcessLock {int fd; explicit ProcessLock(const std::string& path):fd(open(path.c_str(),O_CREAT|O_RDWR|O_CLOEXEC|O_NOFOLLOW,0600)){if(fd<0)throw std::runtime_error("cannot open lab lock");struct stat st{};if(fstat(fd,&st)||!S_ISREG(st.st_mode)||st.st_uid!=getuid()||(st.st_mode&077)||flock(fd,LOCK_EX|LOCK_NB)){close(fd);throw std::runtime_error("another lab instance is active or lock is unsafe");}} ~ProcessLock(){close(fd);} };
void on_signal(int){interrupted.store(true);}
std::vector<std::string> tokens(const std::string& line){std::istringstream s(line);std::vector<std::string>a;std::string t;while(s>>t)a.push_back(t);return a;}
U64 num(const std::string& s){if(s.empty()||s[0]=='-'||s[0]=='+')throw std::runtime_error("expected unsigned number");size_t end=0;auto n=std::stoull(s,&end,s.size()>2&&s[0]=='0'&&(s[1]=='x'||s[1]=='X')?16:10);if(end!=s.size())throw std::runtime_error("invalid number");return n;}
unsigned bounded(const std::string&s,unsigned min,unsigned max){auto n=num(s);if(n<min||n>max)throw std::runtime_error("number out of range");return static_cast<unsigned>(n);}
std::string ask(const std::string& prompt){std::cout<<prompt<<std::flush;std::string s;if(!std::getline(std::cin,s))throw std::runtime_error("input closed");return s;}
bool yes(const std::string& prompt){return ask(prompt+" [YES]: ")=="YES";}
std::string secret(){if(!isatty(STDIN_FILENO))throw std::runtime_error("credentials require interactive terminal");char* p=getpass("Camera password (hidden): ");if(!p)throw std::runtime_error("password input failed");std::string s(p);explicit_bzero(p,std::strlen(p));return s;}
void usage(){std::cout<<R"(
Commands (help):
  discover                      List Sony cameras (USB / network)
  connect INDEX                 Connect one discovered camera; enrol if necessary
  sessions                      List sessions and their state
  select INDEX                  Select connected camera by session index
  disconnect                    Disconnect selected camera
  forget INDEX                  Delete saved credentials for discovered camera
  info                          Model, firmware, lens, battery and key settings
  caps [PROPERTY]               Runtime property capabilities and numeric values
  get PROPERTY                  Read one property
  set PROPERTY VALUE            Set a safe numeric property and verify readback
  prepare N                     RAW, card only, MF, drive N (1/3/5/9 at 1 EV)
  single [TIMEOUT_S]            Prepare and capture one image
  bracket N [TIMEOUT_S]         Prepare and run native bracket (3/5/9)
  bench N CYCLES [TIMEOUT_S]     Repeat selected capture mode; statistics + CSV
  bench-set PROPERTY A B CYCLES Alternate two settings; readback statistics
  characterize CYCLES           Short/long capture & setting tests; 27 images/cycle
  validate                      Fixed 21-image lab sequence, including long bracket
  multi N [TIMEOUT_S]           Concurrent capture on all connected sessions
  clock                         Display UTC host time, no change
  sync-clock                    Legacy date/time write, waits for SDK result
  zone                          Request camera date/time/area/DST (if advertised)
  sync-zone +/-HHMM 0|1          Sync local time + area + daylight (if advertised)
  watch SECONDS                 Observe connection state / recovery, no capture
  events                        Recent callback events (relative monotonic time)
  recover                       Explicit recovery after uncertain capture/link
  recover-auto                  Noninteractive recovery (quarantine enforced)
  power                         Battery and external power status
  logs                          Show persistent .log and .csv base path
  quit                          Disconnect all sessions and exit

Append --yes to bench, characterize, validate or multi to explicitly approve writes.
Timeout argument is a minimum; actual budget includes expected exposure duration.
Values: decimal or 0x hex. ShutterSpeed: 65661=1/125, 66536=1/1000,
65540=1/4, 2621450=4s. FNumber: 560=f/5.6. IsoSensitivity: 100=ISO100.
Settings/capture tests change camera configuration and write RAW files to slot 1.
Benchmarks measure SDK callback/readback latency, NOT physical shutter latency.
Do not use during a live eclipse. Ctrl-C requests cancellation (SDK call may block).
)";}
void print_property(const Property&p,bool detailed){std::cout<<p.name<<" = ";if(!p.readable)std::cout<<"<not readable>";else if(!p.text.empty())std::cout<<p.text;else std::cout<<p.value<<" (0x"<<std::hex<<p.value<<std::dec<<')';std::cout<<" ["<<(p.readable?'R':'-')<<(p.writable?'W':'-')<<']';if(detailed){std::cout<<" type=0x"<<std::hex<<p.type<<std::dec;if(!p.choices.empty()){std::cout<<" choices=";for(auto v:p.choices)std::cout<<v<<"(0x"<<std::hex<<v<<std::dec<<") ";}}std::cout<<'\n';}
void stats_line(const std::string& label,const std::vector<double>& v){if(v.empty()){std::cout<<label<<": no samples\n";return;}auto s=stats(v);std::cout<<std::fixed<<std::setprecision(3)<<label<<" n="<<v.size()<<" mean="<<s.mean<<" median="<<s.median<<" sd="<<s.sd<<" p95="<<s.p95<<" p99="<<s.p99<<" max="<<s.max<<" ms\n";}
void print_result(const Result&r){std::cout<<r.status<<"  "<<r.received<<'/'<<r.expected<<"  API return="<<r.command_ms<<" ms, first callback="<<r.first_ms<<" ms, last callback="<<r.last_ms<<" ms, ready observed="<<r.ready_ms<<" ms\n";}
void summarize(const Report& report){
    std::map<std::string,std::vector<double>> groups;
    for(const auto& run:report.runs){const auto& r=run.result;if(!r.ok)continue;
        auto key=std::to_string(run.count)+" images, shutter="+std::to_string(run.shutter);
        groups[key+" API return"].push_back(r.command_ms);
        groups[key+" first callback"].push_back(r.first_ms);
        groups[key+" last callback"].push_back(r.last_ms);
        groups[key+" ready (includes quiet period)"].push_back(r.ready_ms);
    }
    for(auto& g:groups)stats_line(g.first,g.second);
    for(auto& g:report.setting_samples)stats_line(g.first+" readback",g.second);
    std::cout<<(report.ok()?"EVENTS_OK":"INCOMPLETE")<<" "<<report.received<<'/'<<report.requested<<" callbacks; verify RAW and EXIF separately.\n";
}
class Console {
    Controller backend;
    std::vector<Device> devices;
    std::optional<size_t> selected;
    Session& active(){if(!selected)throw std::runtime_error("no selected camera session");return backend.session(*selected);}
    static void arity(const std::vector<std::string>& a,size_t lo,size_t hi){if(a.size()<lo||a.size()>hi)throw std::runtime_error("invalid arguments; see help");}
    Device device_at(const std::string& index){if(devices.empty())throw std::runtime_error("run discover first");return devices.at(bounded(index,0,static_cast<unsigned>(devices.size()-1)));}
    void connect_device(const Device& d){
        Credentials c;bool save=false;
        if(d.auth){
            auto fp=backend.fingerprint(d);auto saved=backend.saved(d);
            if(saved){if(saved->fingerprint!=fp)throw std::runtime_error("fingerprint changed; refuse connection, verify independently before forget/enrol");c=*saved;}
            else{
                std::cout<<"Camera presented fingerprint: "<<fp<<"\nCheck it against the camera or an independently trusted reference, not this discovery output.\n";
                c.fingerprint=ask("Enter independently verified fingerprint: ");if(c.fingerprint!=fp)throw std::runtime_error("fingerprint verification failed");
                c.user=ask("Camera username: ");c.password=secret();
                save=yes("Store credentials locally in a mode-0600 plaintext file after successful authentication?");
            }
        }
        selected=backend.connect(d,c,save);
        std::cout<<"Connected: session "<<*selected<<" — "<<d.model<<" / "<<d.transport<<'\n';
        if(save)std::cout<<(backend.saved(d)?"Credentials stored locally.\n":"Credential save failed; see log.\n");
        if(active().info().blocked)std::cout<<"Previous capture pending or session unsafe; run recover after inspecting card.\n";
    }
    static void zone_print(const Zone& z){std::cout<<"Camera local date/time="<<z.date<<" area="<<z.area<<" daylight="<<z.daylight<<'\n';}
    static void show_run(const Run& r){std::cout<<r.device.model<<" / "<<r.count<<" images: ";print_result(r.result);}
public:
    Console(std::unique_ptr<Provider> p,const std::string& path):backend(std::move(p),path){}
    bool execute(std::vector<std::string> a){
        if(a.empty())return true;const auto& cmd=a[0];
        bool automatic=false;
        if(a.size()>1&&a.back()=="--yes"){if(cmd!="bench"&&cmd!="characterize"&&cmd!="validate"&&cmd!="multi")throw std::runtime_error("--yes only supported for capture test commands");automatic=true;a.pop_back();}
        if(cmd=="quit"||cmd=="q")return false;
        if(cmd=="help"){usage();return true;}
        if(cmd=="discover"){
            arity(a,1,1);devices=backend.discover();std::cout<<devices.size()<<" camera(s)\n";
            for(size_t i=0;i<devices.size();++i){auto& d=devices[i];std::cout<<i<<"  "<<d.model<<"  "<<d.transport<<"  id="<<d.id<<'\n';}return true;
        }
        if(cmd=="connect"){arity(a,2,2);connect_device(device_at(a[1]));return true;}
        if(cmd=="forget"){arity(a,2,2);auto d=device_at(a[1]);if(yes("Forget locally stored credentials for "+d.model+"?"))backend.forget(d);return true;}
        if(cmd=="sessions"){
            for(const auto& [i,s]:backend.sessions())std::cout<<(selected&&*selected==i?"* ":"  ")<<i<<" "<<s.device.model<<" / "<<s.device.transport<<" connected="<<s.state.connected<<" blocked="<<s.blocked<<" generation="<<s.state.generation<<'\n';
            return true;
        }
        if(cmd=="select"){arity(a,2,2);auto i=static_cast<size_t>(num(a[1]));backend.session(i);selected=i;return true;}
        if(cmd=="logs"){std::cout<<backend.log_path()<<".log / .csv\n";return true;}
        if(cmd=="clock"){std::cout<<utc_now()<<" (host; synchronization not independently established)\n";return true;}
        if(cmd=="multi"){
            arity(a,2,3);auto n=bounded(a[1],1,9);drive(n);auto timeout=a.size()==3?bounded(a[2],1,300):30;
            if(automatic||yes("Prepare and capture on all connected cameras?")){for(const auto& r:backend.multi(n,timeout))show_run(r);std::cout<<"Concurrent host tasks, not proven synchronized physical exposure.\n";}return true;
        }
        auto& s=active();
        if(cmd=="disconnect"){arity(a,1,1);backend.disconnect(*selected);selected.reset();}
        else if(cmd=="info"){
            auto d=s.device();std::cout<<d.model<<" "<<d.transport<<" id="<<d.id<<'\n';
            const std::set<std::string> keys={"SoftwareVersion","LensModelName","BatteryRemain","MediaSLOT1_RemainingNumber","ShutterSpeed","FNumber","IsoSensitivity","DriveMode","FocusMode","ShutterType","FileType","StillImageStoreDestination","RecordingMedia","ExposureProgramMode","LongExposureNR","BracketOrder","DateTime_Settings","AreaTimeZoneSettingVersion","MediaSLOT1_WritingState","S1","S2"};
            for(auto p:s.properties())if(keys.count(p.name))print_property(p,false);
        }
        else if(cmd=="caps"){arity(a,1,2);if(a.size()==2)print_property(s.read(a[1]),true);else for(auto p:s.properties())print_property(p,true);}
        else if(cmd=="get"){arity(a,2,2);print_property(s.read(a[1]),false);}
        else if(cmd=="set"){arity(a,3,3);std::cout<<"Verified readback in "<<s.set(a[1],num(a[2]))<<" ms (0 = already set)\n";}
        else if(cmd=="prepare"){arity(a,2,2);auto n=bounded(a[1],1,9);s.prepare(n);std::cout<<"Prepared RAW/card with operator focus and drive "<<n<<". Exposure and shutter type otherwise unchanged.\n";}
        else if(cmd=="single"||cmd=="bracket"){
            unsigned n=1,timeout=30;if(cmd=="single"){arity(a,1,2);if(a.size()==2)timeout=bounded(a[1],1,300);}else{arity(a,2,3);n=bounded(a[1],3,9);if(a.size()==3)timeout=bounded(a[2],1,300);}print_result(s.take(n,timeout));
        }
        else if(cmd=="bench"){
            arity(a,3,4);unsigned n=bounded(a[1],1,9),cycles=bounded(a[2],1,1000),timeout=a.size()==4?bounded(a[3],1,300):30;drive(n);
            if(automatic||yes("Write up to "+std::to_string(n*cycles)+" RAW files?"))summarize(s.benchmark(n,cycles,timeout,show_run));
        }
        else if(cmd=="bench-set"){arity(a,5,5);stats_line(a[1]+" readback",s.benchmark_setting(a[1],num(a[2]),num(a[3]),bounded(a[4],1,1000)));}
        else if(cmd=="characterize"||cmd=="validate"){
            bool validate=cmd=="validate";arity(a,validate?1:2,validate?1:2);unsigned cycles=validate?1:bounded(a[1],1,100);
            if(automatic||yes(std::string(validate?"Run 21-photo validation":"Run characterization (27 photos/cycle)")+"; modifies exposure, ISO, drive, focus, RAW and destination, no automatic restore?"))summarize(s.scenario(validate,cycles,show_run));
        }
        else if(cmd=="sync-clock"){
            arity(a,1,1);std::cout<<"Host UTC: "<<utc_now()<<". Legacy SDK uses host timezone; confirm the host clock and timezone first.\n";
            if(yes("Host clock/source/timezone verified; write date/time to camera?")){s.sync_clock(true);std::cout<<"SDK reported date/time setting OK. Check camera clock and EXIF independently.\n";}
        }
        else if(cmd=="zone"){arity(a,1,1);zone_print(s.zone());}
        else if(cmd=="sync-zone"){
            arity(a,3,3);auto dst=bounded(a[2],0,1)!=0;zone_print(local_zone(a[1],dst));
            if(yes("Host UTC verified; apply base offset and daylight (DST assumed +1 hour)?")){zone_print(s.sync_zone(a[1],dst,true));std::cout<<"Zone readback received; check clock and EXIF.\n";}
        }
        else if(cmd=="watch"){
            arity(a,2,2);std::cout<<"Watching; disconnect/reconnect physical link if desired. No captures.\n";
            s.watch(bounded(a[1],1,600),[](const State& st){std::cout<<utc_now()<<" connected="<<st.connected<<" generation="<<st.generation<<" faults="<<st.faults<<'\n';});
            std::cout<<"Watch ended. Check sessions for recovery status.\n";
        }
        else if(cmd=="events"){
            auto state=s.info().state;auto start=state.events.size()>30?state.events.size()-30:0;for(size_t i=start;i<state.events.size();++i){auto& e=state.events[i];std::cout<<std::chrono::duration_cast<std::chrono::milliseconds>(e.when.time_since_epoch()).count()<<" monotonic_ms "<<e.kind<<" code=0x"<<std::hex<<e.code<<std::dec<<'\n';}
        }
        else if(cmd=="power"){arity(a,1,1);std::cout<<s.power()<<'\n';}
        else if(cmd=="recover-auto"){arity(a,1,1);s.recover_auto();std::cout<<"Recovered; previous uncertain capture is not replayed.\n";}
        else if(cmd=="recover"){
            arity(a,1,1);if(yes("Inspect the card for partial/duplicate shots and check camera is idle. Acknowledge previous uncertain result?")){s.recover(true);std::cout<<"Host session ready for new commands. Previous capture remains unverified.\n";}
        }
        else throw std::runtime_error("unknown command; see help");
        return true;
    }
    void error(const std::exception& e){std::cerr<<"ERROR: "<<e.what()<<'\n';backend.record_error(e.what());}
};
}
int main(){using namespace lab;umask(077);std::signal(SIGINT,on_signal);std::signal(SIGTERM,on_signal);try{
 ProcessLock lock(state_dir()+"/lab.lock");
#ifdef LAB_MOCK
 auto provider=make_mock();std::cout<<"SONY REMOTE LAB 0.2.0 — SIMULATION ONLY\n";
#else
 auto provider=make_sony();std::cout<<"SONY REMOTE LAB 0.2.0 — NATIVE SONY SDK (experimental)\n";
#endif
 auto base=state_dir()+"/session-"+std::to_string(static_cast<long long>(std::time(nullptr)))+"-"+std::to_string(getpid());Console console(std::move(provider),base);std::cout<<"Type help. Logs: "<<base<<"\n";std::string line;while(std::cout<<"lab> "<<std::flush,std::getline(std::cin,line)){interrupted.store(false);try{if(!console.execute(tokens(line)))break;}catch(const std::exception&e){console.error(e);}}return 0;}catch(const std::exception&e){std::cerr<<"FATAL: "<<e.what()<<'\n';return 1;}}
