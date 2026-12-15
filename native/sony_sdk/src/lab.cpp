#include "lab.hpp"
#include <algorithm>
#include <cmath>
#include <ctime>
#include <iomanip>
#include <sstream>
#include <thread>
#include <filesystem>
#include <fcntl.h>
#include <sys/stat.h>
#include <unistd.h>
#include <cstdlib>
#include <cerrno>
#include <cstring>
namespace lab {
using namespace std::chrono_literals;
std::atomic<bool> interrupted{false};
static_assert(std::atomic<bool>::is_always_lock_free, "signal cancellation requires lock-free atomic");
static void check_interrupt(){if(interrupted.load())throw std::runtime_error("operator interrupted");}
static double ms(Time a,Time b){return std::chrono::duration<double,std::milli>(b-a).count();}
static void check(const State& before,const State& after){if(!after.connected||after.network_degraded||after.generation!=before.generation||after.faults!=before.faults) throw std::runtime_error("connection changed or SDK reported error; outcome uncertain");}
std::string utc_now(){ auto now=std::chrono::system_clock::now(); auto t=std::chrono::system_clock::to_time_t(now); std::tm tm{}; gmtime_r(&t,&tm); char b[32]; std::strftime(b,sizeof b,"%Y-%m-%dT%H:%M:%S",&tm); auto frac=std::chrono::duration_cast<std::chrono::milliseconds>(now.time_since_epoch()).count()%1000; std::ostringstream s; s<<b<<'.'<<std::setw(3)<<std::setfill('0')<<frac<<'Z';return s.str(); }
static std::string quote(std::string s){std::string r="\""; for(char c:s){if(c=='\"')r+='\"'; if(c=='\r'||c=='\n')r+=' ';else r+=c;}return r+'\"';}
Log::Log(const std::string& p):path(p),out(p+".log",std::ios::app),csv(p+".csv",std::ios::app){if(!out||!csv)throw std::runtime_error("cannot open logs");if(csv.tellp()==0)csv<<"utc,camera,status,expected,received,command_ms,first_callback_ms,last_callback_ms,ready_ms,event_offsets_ms\n";}
void Log::write(const std::string& id,const std::string& action,const std::string& message){std::lock_guard<std::mutex> l(m);out<<utc_now()<<' '<<id<<' '<<action<<' '<<message<<'\n'<<std::flush;}
void Log::capture(const std::string& id,const Result& r){std::lock_guard<std::mutex> l(m);std::ostringstream offsets;for(auto v:r.events_ms)offsets<<v<<';';csv<<utc_now()<<','<<quote(id)<<','<<quote(r.status)<<','<<r.expected<<','<<r.received<<','<<r.command_ms<<','<<r.first_ms<<','<<r.last_ms<<','<<r.ready_ms<<','<<quote(offsets.str())<<'\n'<<std::flush;out<<utc_now()<<' '<<id<<" capture "<<r.status<<' '<<r.received<<'/'<<r.expected<<'\n'<<std::flush;}
Property property(Camera& c,const std::string& name){for(auto p:c.properties())if(p.name==name)return p;throw std::runtime_error("property unavailable: "+name);}
U64 get(Camera& c,const std::string& name){auto p=property(c,name);if(!p.readable)throw std::runtime_error("property not readable: "+name);return p.value;}
double set_verified(Camera& c,const std::string& name,U64 value,std::chrono::milliseconds timeout){check_interrupt();auto before=c.state();if(!before.connected)throw std::runtime_error("not connected");auto p=property(c,name);if(!p.readable||!p.writable)throw std::runtime_error("property not readable/writable: "+name);if(!p.choices.empty()&&std::find(p.choices.begin(),p.choices.end(),value)==p.choices.end())throw std::runtime_error("unsupported value: "+name);if(p.value==value)return 0;auto start=Clock::now();c.set(name,value);while(Clock::now()-start<timeout){check_interrupt();check(before,c.state());if(get(c,name)==value){check(before,c.state());return ms(start,Clock::now());}std::this_thread::sleep_for(20ms);}throw std::runtime_error("readback timeout: "+name);}
U64 drive(unsigned n){switch(n){case 1:return 1;case 3:return 0x4030a;case 5:return 0x4030b;case 9:return 0x4030c;default:throw std::runtime_error("supported counts: 1,3,5,9");}}
std::chrono::milliseconds capture_budget(U64 shutter,unsigned count,unsigned minimum_seconds){
 drive(count);
 if(shutter>0xffffffffULL || minimum_seconds>300)throw std::runtime_error("unsupported capture budget");
 auto numerator=shutter>>16, denominator=shutter&0xffff;
 if(!numerator||!denominator)throw std::runtime_error("unsupported shutter encoding (bulb or unknown)");
 double exposure=double(numerator)/denominator, total=0;
 for(int ev=-int(count/2);ev<=int(count/2);++ev)total+=std::ldexp(exposure,ev);
 // Allow exposure-length dark frames, transport overhead and write settling.
 double seconds=std::max(double(minimum_seconds),2*total+10+count);
 if(seconds>3600)throw std::runtime_error("capture budget exceeds one hour");
 return std::chrono::milliseconds(static_cast<long long>(std::ceil(seconds*1000)));
}
std::string power_source(U64 level){
 if(level>=0x10000&&level<=0x10005)return "usb";
 if(level>=1&&level<=8)return "battery";
 return "unknown";
}
void prepare(Camera& c,unsigned count){set_verified(c,"FocusMode",1);set_verified(c,"FileType",2);set_verified(c,"StillImageStoreDestination",2);set_verified(c,"DriveMode",drive(count));}
Result capture(Camera& c,unsigned count,std::chrono::milliseconds timeout,std::chrono::milliseconds quiet){Result r;r.expected=count;bool pressed=false;Time start{};State baseline{};bool started=false;auto collect=[&](const State& s){r.received=static_cast<unsigned>(s.captures>=baseline.captures?s.captures-baseline.captures:0);r.events_ms.clear();for(const auto&e:s.events)if(e.kind=="capture"&&e.when>=start)r.events_ms.push_back(ms(start,e.when));std::sort(r.events_ms.begin(),r.events_ms.end());if(!r.events_ms.empty()){r.first_ms=r.events_ms.front();r.last_ms=r.events_ms.back();}};try{check_interrupt();if(timeout<=0ms||quiet<0ms)throw std::runtime_error("invalid timing");auto initial=c.state();if(!initial.connected||initial.network_degraded)throw std::runtime_error("not connected");if(get(c,"DriveMode")!=drive(count)||get(c,"FocusMode")!=1||get(c,"FileType")!=2||get(c,"StillImageStoreDestination")!=2)throw std::runtime_error("capture configuration mismatch; run prepare");if(get(c,"S1")!=1||get(c,"S2")!=1||get(c,"MediaSLOT1_WritingState")!=1)throw std::runtime_error("camera not idle or slot 1 busy");auto old_content=get(c,"MediaSLOT1_ContentsInfoListUpdateTime");auto media=get(c,"RecordingMedia");if(media!=1)throw std::runtime_error("v0.1 supports capture to slot 1 only");std::this_thread::sleep_for(quiet);check_interrupt();baseline=c.state();check(initial,baseline);if(baseline.captures!=initial.captures)throw std::runtime_error("unexpected capture before command");start=Clock::now();started=true;pressed=true;c.release(true);r.command_ms=ms(start,Clock::now());auto deadline=start+timeout;while(Clock::now()<deadline){check_interrupt();auto s=c.state();collect(s);check(baseline,s);if(r.received>count)throw std::runtime_error("extra capture events");if(r.received==count){c.release(false);pressed=false;break;}std::this_thread::sleep_for(10ms);}if(pressed)throw std::runtime_error("capture event timeout");std::optional<Time> stable;while(Clock::now()<deadline){check_interrupt();auto s=c.state();collect(s);check(baseline,s);if(r.received!=count)throw std::runtime_error("extra capture events after release");bool ready=get(c,"S1")==1&&get(c,"S2")==1&&get(c,"MediaSLOT1_WritingState")==1&&get(c,"MediaSLOT1_ContentsInfoListUpdateTime")!=old_content;if(ready){if(!stable)stable=Clock::now();if(Clock::now()-*stable>=quiet){auto final=c.state();collect(final);check(baseline,final);if(r.received!=count||r.events_ms.size()!=count)throw std::runtime_error("event count/timestamp mismatch");r.ready_ms=ms(start,Clock::now());r.ok=true;r.status="EVENTS_OK";return r;}}else stable.reset();std::this_thread::sleep_for(20ms);}throw std::runtime_error("camera ready/write timeout");}catch(const std::exception&e){r.status=std::string("UNCERTAIN: ")+e.what();if(pressed){try{c.release(false);}catch(...){r.status+="; RELEASE UP FAILED";}}if(started){try{collect(c.state());}catch(...){}}return r;}}
Stats stats(std::vector<double> v){if(v.empty())throw std::runtime_error("no samples");std::sort(v.begin(),v.end());Stats s;for(auto x:v)s.mean+=x;s.mean/=v.size();for(auto x:v)s.sd+=(x-s.mean)*(x-s.mean);s.sd=std::sqrt(s.sd/v.size());s.median=v.size()%2?v[v.size()/2]:(v[v.size()/2-1]+v[v.size()/2])/2;auto q=[&](double p){return v[static_cast<size_t>(std::ceil(p*v.size()))-1];};s.p95=q(.95);s.p99=q(.99);s.max=v.back();return s;}
std::string state_dir(){auto home=std::getenv("HOME");if(!home)throw std::runtime_error("HOME unset");std::string d=std::string(home)+"/.sony-remote-lab";if(mkdir(d.c_str(),0700)!=0&&errno!=EEXIST)throw std::runtime_error("cannot create state directory");struct stat st{};if(lstat(d.c_str(),&st)||!S_ISDIR(st.st_mode)||st.st_uid!=getuid()||(st.st_mode&077))throw std::runtime_error("unsafe state directory permissions");return d;}
static std::string cred_path(const std::string& id){std::ostringstream s;s<<state_dir()<<"/cred-";for(unsigned char c:id)s<<std::hex<<std::setw(2)<<std::setfill('0')<<static_cast<unsigned>(c);return s.str();}
std::optional<Credentials> load_credentials(const std::string& id){auto path=cred_path(id);int fd=open(path.c_str(),O_RDONLY|O_NOFOLLOW|O_CLOEXEC);if(fd<0){if(errno==ENOENT)return std::nullopt;throw std::runtime_error("cannot open credential record");}struct stat st{};if(fstat(fd,&st)||!S_ISREG(st.st_mode)||st.st_uid!=getuid()||(st.st_mode&077)||st.st_size>4096){close(fd);throw std::runtime_error("unsafe credential file");}std::string data;char b[256];ssize_t n;while((n=read(fd,b,sizeof b))>0){data.append(b,n);if(data.size()>4096){close(fd);throw std::runtime_error("credential file too large");}}close(fd);if(n<0)throw std::runtime_error("credential read failure");std::istringstream in(data);Credentials c;if(!std::getline(in,c.fingerprint)||!std::getline(in,c.user)||!std::getline(in,c.password)||c.fingerprint.empty()||c.user.empty()||c.password.empty())throw std::runtime_error("invalid credential record");return c;}
void save_credentials(const std::string&id,const Credentials&c){for(auto s:{c.fingerprint,c.user,c.password})if(s.empty()||s.find_first_of("\r\n")!=std::string::npos)throw std::runtime_error("invalid credential field");auto path=cred_path(id);std::string tmpl=path+".tmp-XXXXXX";std::vector<char> b(tmpl.begin(),tmpl.end());b.push_back(0);int fd=mkstemp(b.data());if(fd<0)throw std::runtime_error("credential create failure");auto data=c.fingerprint+'\n'+c.user+'\n'+c.password+'\n';size_t off=0;while(off<data.size()){auto n=write(fd,data.data()+off,data.size()-off);if(n<=0)break;off+=n;}bool ok=off==data.size()&&fsync(fd)==0;ok=close(fd)==0&&ok;if(!ok||rename(b.data(),path.c_str())){unlink(b.data());throw std::runtime_error("credential save failure");}}
void forget_credentials(const std::string&id){auto p=cred_path(id);if(unlink(p.c_str())&&errno!=ENOENT)throw std::runtime_error("cannot remove credential record");}
Zone local_zone(std::string area,bool daylight){if(area.size()!=5||(area[0]!='+'&&area[0]!='-')||!std::all_of(area.begin()+1,area.end(),[](char c){return c>='0'&&c<='9';}))throw std::runtime_error("area must be +/-HHMM");int h=std::stoi(area.substr(1,2)),m=std::stoi(area.substr(3,2));if(h>14||m>=60||(h==14&&m))throw std::runtime_error("invalid offset");int minutes=(h*60+m)*(area[0]=='-'?-1:1)+(daylight?60:0);auto t=std::time(nullptr)+minutes*60;std::tm tm{};gmtime_r(&t,&tm);char b[32];std::strftime(b,sizeof b,"%Y%m%dT%H%M%S",&tm);return {std::string(b)+".0",area,daylight};}
}
