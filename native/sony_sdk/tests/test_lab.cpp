#include "lab.hpp"
#include "controller.hpp"
#include <algorithm>
#include <iostream>
#include <thread>
#include <cmath>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <sstream>
#include <sys/stat.h>
#include <unistd.h>
namespace {
using namespace lab;
using namespace std::chrono_literals;
void expect(bool x,const char* why){if(!x)throw std::runtime_error(why);}
template<class F> void throws(F f,const char* why){try{f();}catch(const std::exception&){return;}throw std::runtime_error(why);}
class Fault final:public Camera {
 std::shared_ptr<Camera> inner; std::string fault; mutable bool sent=false;mutable U64 baseline=0;
public:
 bool up_attempted=false,down_attempted=false,force_generation_change=false,change_on_property_read=false;
 Fault(std::shared_ptr<Camera> c,std::string f):inner(std::move(c)),fault(std::move(f)){}
 U64 pre_af_off()const override{return inner->pre_af_off();}
 Device device()const override{return inner->device();}
 State state()const override{auto s=inner->state();if(force_generation_change)++s.generation;if(sent&&fault=="missing"&&s.captures>baseline){--s.captures;auto it=std::find_if(s.events.rbegin(),s.events.rend(),[](const Event&e){return e.kind=="capture";});if(it!=s.events.rend())s.events.erase(std::next(it).base());}if(sent&&fault=="extra"&&s.captures>baseline){++s.captures;s.events.push_back({"capture",0,Clock::now()});}if(sent&&fault=="network"&&s.captures>baseline){s.network_degraded=true;++s.faults;}if(sent&&fault=="link"&&s.captures>baseline){s.connected=false;++s.generation;}return s;}
 std::vector<Property> properties()override{auto p=inner->properties();if(change_on_property_read)force_generation_change=true;if(sent&&fault=="busy")for(auto& x:p)if(x.name=="MediaSLOT1_WritingState")x.value=2;return p;}
 void set(const std::string& n,U64 v)override{if(fault!="set-timeout")inner->set(n,v);}
 void release(bool down)override{if(down){down_attempted=true;baseline=inner->state().captures;sent=true;}else{up_attempted=true;if(fault=="up-fail")throw std::runtime_error("simulated release failure");}inner->release(down);}
 void disconnect()override{inner->disconnect();}
 void sync_date(U64 e)override{inner->sync_date(e);}
 Zone read_zone()override{return inner->read_zone();}
 void set_zone(const Zone&z)override{inner->set_zone(z);}
};
}
int main(){using namespace lab;using namespace std::chrono_literals;try{auto p=make_mock();auto d=p->discover();expect(d.size()==2,"discovery count");auto c=p->connect(d[0],{});expect(get(*c,"IsoSensitivity")==100,"initial ISO");expect(set_verified(*c,"IsoSensitivity",200)>=0,"ISO write");expect(get(*c,"IsoSensitivity")==200,"ISO readback");expect(set_verified(*c,"IsoSensitivity",200)==0,"no-op");throws([&]{set_verified(*c,"IsoSensitivity",123);},"invalid value accepted");throws([&]{get(*c,"unknown");},"unknown property accepted");throws([&]{drive(2);},"unsupported drive accepted");expect(drive(7)==0x4031c,"BRK7 encoding");for(unsigned n:{1,3,5,7,9}){prepare(*c,n);auto r=capture(*c,n,2s,20ms);expect(r.ok,"mock capture failed");expect(r.received==n&&r.events_ms.size()==n,"wrong callback count");expect(r.release_monotonic_ns>0,"release timestamp missing");expect(r.first_ms>=0&&r.last_ms>=r.first_ms&&r.ready_ms>=r.last_ms,"timing order");expect(get(*c,"S1")==1&&get(*c,"S2")==1,"release not reset");}
 for(auto f:{"missing","extra","link","network","busy","up-fail"}){auto inner=p->connect(d[0],{});prepare(*inner,1);Fault camera(inner,f);auto r=capture(camera,1,220ms,10ms);expect(!r.ok,"fault passed");expect(camera.up_attempted,"release cleanup absent");if(std::string(f)=="up-fail")expect(r.status.find("RELEASE UP FAILED")!=std::string::npos,"release failure not reported");}
 Fault no_set(p->connect(d[0],{}),"set-timeout");throws([&]{set_verified(no_set,"IsoSensitivity",200,40ms);},"readback timeout not detected");
 prepare(*c,1);interrupted.store(true);expect(!capture(*c,1,200ms,0ms).ok,"interrupted capture passed");interrupted.store(false);
 expect(capture_budget(655370,9,30)>80s,"long bracket budget");expect(capture_budget(65540,9,30)>30s,"long bracket margin");expect(capture_budget(65661,1,30)==30s,"short budget floor");throws([&]{capture_budget(0,9);},"invalid shutter accepted");expect(power_source(0x10003)=="usb"&&power_source(3)=="battery"&&power_source(0xfffffffd)=="unknown","power decoding");
 auto q=stats({1,2,3,4});expect(q.mean==2.5&&q.median==2.5&&q.max==4&&q.p95==4,"statistics");expect(std::abs(q.sd-std::sqrt(1.25))<1e-10,"population sd");throws([&]{stats({});},"empty stats");
 auto z=local_zone("+0200",false);expect(z.area=="+0200"&&!z.daylight&&z.date.size()==17,"timezone shape");c->set_zone(z);expect(c->read_zone().date==z.date,"timezone mock readback");c->sync_date(1797353524);throws([&]{local_zone("+9999",false);},"bad timezone accepted");
 char tmp[]="/tmp/sony-lab-test-XXXXXX";auto dir=mkdtemp(tmp);expect(dir!=nullptr,"temp directory");setenv("HOME",dir,1);expect(!load_credentials("camera-1"),"unexpected credentials");save_credentials("camera-1",{"abc","test-user","test-password"});auto cred=load_credentials("camera-1");expect(cred&&cred->fingerprint=="abc"&&cred->password=="test-password","credential roundtrip");for(auto& e:std::filesystem::directory_iterator(state_dir())){struct stat st{};expect(!stat(e.path().c_str(),&st)&&(st.st_mode&077)==0,"credential mode unsafe");}forget_credentials("camera-1");expect(!load_credentials("camera-1"),"forget failed");{Log l(state_dir()+"/test");l.write("mock","test","done");Result r;r.expected=1;r.received=1;r.status="EVENTS_OK";l.capture("mock",r);}expect(std::filesystem::file_size(state_dir()+"/test.csv")>0,"CSV empty");{Log l(state_dir()+"/recovery");auto inner=p->connect(d[0],{});auto fault=std::make_shared<Fault>(inner,"network");Session session(fault,l);auto r=session.take(1,1);expect(!r.ok&&session.info().blocked,"network fault must block");throws([&]{session.recover_auto();},"unsafe automatic recovery accepted");throws([&]{session.take(1,1);},"uncertain capture replay permitted");}
 {Log l(state_dir()+"/inherited");Session session(p->connect(d[0],{}),l);expect(session.info().blocked,"inherited marker not respected");throws([&]{session.recover_auto();},"inherited marker auto-cleared");session.recover(true);expect(!session.info().blocked,"manual recovery failed");expect(session.power().find("external_power=battery")!=std::string::npos,"power state");}
 // Deadline must be checked at the actual release boundary, even if an
 // admission callback took too long. No shutter command or timestamp.
 {auto inner=p->connect(d[0],{});prepare(*inner,1);Fault fault(inner,"none");auto r=capture(fault,1,1s,0ms,{},false,1,1);expect(!r.ok&&!r.release_attempted&&!fault.down_attempted&&r.release_monotonic_ns==0,"expired release admitted");}
 // Guarded diagnostics: native generation changes, external settings,
 // and expiration during pre-release work all refuse release.
 auto deadline_ns=[](){timespec t{};if(clock_gettime(CLOCK_MONOTONIC,&t))throw std::runtime_error("clock failure");return static_cast<U64>(t.tv_sec)*1000000000ULL+static_cast<U64>(t.tv_nsec)+5000000000ULL;};
 // The same-boot production marker records a bounded quarantine. Expiration
 // permits only idle reconciliation, not replay or accounting of the old PHOTO.
 {std::ifstream boot("/proc/sys/kernel/random/boot_id");std::string id;boot>>id;expect(!id.empty(),"boot id unavailable");
  std::ostringstream path;path<<state_dir()<<"/pending-";for(unsigned char ch:d[0].id)path<<std::hex<<std::setw(2)<<std::setfill('0')<<static_cast<unsigned>(ch);
  auto write_marker=[&](const std::string& bid,U64 time){std::ofstream out(path.str());out<<"production-v2 "<<bid<<" "<<time<<"\n";};
  write_marker(id,deadline_ns()+30000000000ULL);
  {Log l(state_dir()+"/quarantine-active");Session session(p->connect(d[0],{}),l);expect(session.info().blocked&&!session.info().reconciliation_required,"known quarantine not restored");throws([&]{session.recover_auto();},"unexpired quarantine cleared");expect(session.info().pending_capture,"pending marker lost");}
  write_marker(id,deadline_ns()-5000000000ULL);
  {Log l(state_dir()+"/quarantine-expired");Session session(p->connect(d[0],{}),l);session.recover_auto();expect(!session.info().blocked&&!session.info().pending_capture&&session.info().state.captures==0,"expired quarantine did not reconcile without capture");}
  write_marker("00000000-0000-0000-0000-000000000000",1);
  {Log l(state_dir()+"/quarantine-other-boot");Session session(p->connect(d[0],{}),l);expect(session.info().reconciliation_required,"cross-boot marker accepted");throws([&]{session.recover_auto();},"cross-boot marker auto-cleared");session.recover(true);}}
 {Log l(state_dir()+"/stale-diagnostic");auto fault=std::make_shared<Fault>(p->connect(d[0],{}),"none");Session session(fault,l);auto plan=session.prepare_diagnostic(1,65661);fault->force_generation_change=true;expect(!session.matches_diagnostic(plan),"generation changed but preparation valid");throws([&]{session.fire_diagnostic(plan,1,deadline_ns());},"stale native preparation accepted");expect(!fault->down_attempted&&!session.info().pending_capture,"stale token released or marked pending");}
 {Log l(state_dir()+"/during-admission");auto fault=std::make_shared<Fault>(p->connect(d[0],{}),"none");Session session(fault,l);auto plan=session.prepare_diagnostic(1,65661);fault->change_on_property_read=true;auto r=session.fire_diagnostic(plan,1,deadline_ns());expect(!r.ok&&!r.release_attempted&&!fault->down_attempted&&!session.info().pending_capture,"generation race admitted shutter");}
 {Log l(state_dir()+"/external-setting");auto inner=p->connect(d[0],{});auto fault=std::make_shared<Fault>(inner,"none");Session session(fault,l);auto plan=session.prepare_diagnostic(1,65661);inner->set("IsoSensitivity",200);auto r=session.fire_diagnostic(plan,1,deadline_ns());expect(!r.ok&&!r.release_attempted&&!fault->down_attempted&&!session.info().pending_capture,"changed ISO admitted shutter");}
 std::filesystem::remove_all(dir);
 c->disconnect();expect(!c->state().connected,"disconnect");std::cout<<"All core simulation checks passed\n";return 0;}catch(const std::exception&e){std::cerr<<e.what()<<'\n';return 1;}}
