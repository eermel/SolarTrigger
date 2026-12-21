#include "lab.hpp"
#include <algorithm>
#include <cstdlib>
#include <thread>
namespace lab {
using namespace std::chrono_literals;
namespace {
class Mock final: public Camera {
 Device d; mutable std::mutex m; State s; std::map<std::string,Property> p; Zone zone{"20261215T120000.0","+0000",false}; unsigned property_reads=0; std::thread worker; bool stop=false;
 void event(const std::string& kind,U64 code=0){s.events.push_back({kind,code,Clock::now()});if(s.events.size()>4096)s.events.erase(s.events.begin(),s.events.begin()+1024);}
 void add(std::string n,U64 v,bool w=false,std::vector<U64> choices={}){p.emplace(n,Property{n,v,true,w,std::move(choices),{},0});}
 void stop_worker(){ {std::lock_guard<std::mutex> l(m);stop=true;}if(worker.joinable())worker.join(); }
public:
 explicit Mock(Device dev):d(std::move(dev)){s.connected=true;s.generation=1;add("ExposureProgramMode",2,true,{1,2});add("WhiteBalance",1,true,{1,2});add("DriveMode",1,true,{1,0x4030a,0x4030b,0x4031c,0x4030c});add("FocusMode",1,true,{1,2});add("FileType",2,true,{1,2,3});add("StillImageStoreDestination",2,true,{1,2,3});add("ShutterType",2,true,{2,3});add("TimeShiftShooting",2,true,{1,2});add("RAW_FileCompressionType",1,true,{1,2,5});add("AFWithShutter",2,true,{1,2});add("PreAF",2,true,{1,2});add("IsoSensitivity",100,true,{100,200,400});add("ShutterSpeed",65536+125,true,{65536+4000,65536+2000,65536+1000,65536+500,65536+250,65536+125,65536+60,65536+30,65536+15,65536+4,655370});add("FNumber",560,true,{400,560,800});add("S1",1);add("S2",1);add("RecordingMedia",1);add("MediaSLOT1_WritingState",1);add("MediaSLOT1_ContentsInfoListUpdateTime",1);add("MediaSLOT1_RemainingNumber",5000);add("BatteryRemain",90);add("BatteryLevel",5);add("LongExposureNR",1,true,{1,2});add("BracketOrder",1,true,{1,2});
 // Full eclipse range for integrated validation tests; no physical exposure delay.
 if(std::getenv("SOLARTRIGGER_MOCK_ECLIPSE_GRID")){
   auto& speeds=p.at("ShutterSpeed").choices;
   for(U64 code:{65536+8000,65536+8,65536+2,65536+1,2*65536+1,4*65536+1,8*65536+1})
     speeds.push_back(code);
 }
 if(!std::getenv("SOLARTRIGGER_MOCK_NO_MEDIA_STATUS")){
   add("MediaSLOT1_Status",0);
   p.at("MediaSLOT1_Status").text=std::getenv("SOLARTRIGGER_MOCK_NO_CARD")?"absent":"present";
   add("MediaSLOT2_Status",0);p.at("MediaSLOT2_Status").text="absent";
 }
 if(!std::getenv("SOLARTRIGGER_MOCK_NO_ZONE"))add("AreaTimeZoneSettingVersion",1);
 add("DateTime_Settings",0,true);
 p.at("FocusMode").text="MF";p.at("FocusMode").choice_texts={"MF","AF-S"};
 if(!std::getenv("SOLARTRIGGER_MOCK_NO_LENS")){
   add("LensModelName",0);p.at("LensModelName").text="FE 100-400mm F4.5-5.6 GM OSS (mock)";
   add("ZoomDistance",400000);p.at("ZoomDistance").range={100000,400000,1000};
 }else{p.at("FNumber").value=0;p.at("FNumber").choices.clear();}
 }
 ~Mock() override{stop_worker();}
 U64 manual_exposure_mode()const override{return 1;}
 U64 pre_af_off()const override{return 1;}
 U64 daylight_white_balance()const override{return 2;}
 Device device()const override{return d;}
 State state()const override{std::lock_guard<std::mutex>l(m);return s;}
 std::vector<Property> properties()override{std::lock_guard<std::mutex>l(m);if(!s.connected)throw std::runtime_error("mock disconnected");++property_reads;if(property_reads==3&&std::getenv("SOLARTRIGGER_MOCK_RECONNECT_NEW_IP")){++s.generation;++s.faults;event("mock-reconnected");}std::vector<Property> out;for(auto& x:p)out.push_back(x.second);return out;}
 void set(const std::string& name,U64 value)override{std::lock_guard<std::mutex>l(m);auto&v=p.at(name);if(!s.connected||!v.writable||(!v.choices.empty()&&std::find(v.choices.begin(),v.choices.end(),value)==v.choices.end()))throw std::runtime_error("mock rejected setting");v.value=value;event("property");}
 void release(bool down)override{if(!down){std::lock_guard<std::mutex>l(m);if(!s.connected)throw std::runtime_error("mock disconnected");p.at("S1").value=p.at("S2").value=1;return;}if(worker.joinable())worker.join();unsigned count=0;{std::lock_guard<std::mutex>l(m);if(!s.connected||p.at("S2").value!=1)throw std::runtime_error("mock not ready");for(unsigned n:{1,3,5,7,9})if(drive(n)==p.at("DriveMode").value)count=n;p.at("S1").value=p.at("S2").value=2;stop=false;}worker=std::thread([this,count]{for(unsigned i=0;i<count;++i){std::this_thread::sleep_for(12ms);std::lock_guard<std::mutex>l(m);if(stop||!s.connected)return;++s.captures;event("capture");p.at("MediaSLOT1_WritingState").value=2;++p.at("MediaSLOT1_ContentsInfoListUpdateTime").value;}std::this_thread::sleep_for(20ms);std::lock_guard<std::mutex>l(m);if(!stop)p.at("MediaSLOT1_WritingState").value=1;});}
 void disconnect()override{stop_worker();std::lock_guard<std::mutex>l(m);s.connected=false;++s.generation;event("disconnected");}
 void sync_date(U64 epoch)override{if(!epoch)throw std::runtime_error("invalid epoch");std::lock_guard<std::mutex>l(m);event("date_ok");}
 Zone read_zone()override{std::lock_guard<std::mutex>l(m);return zone;}
 void set_zone(const Zone& z)override{std::lock_guard<std::mutex>l(m);zone=z;}
};
class MockProvider final: public Provider{
 bool network;
 unsigned discovery_calls=0;
public:
 explicit MockProvider(bool network_=false):network(network_){}
 std::vector<Device>discover()override{
  // Mock-only fault injection: simulate intermittent empty SDK enumerations.
  ++discovery_calls;
  if(network){const char* misses=std::getenv("SOLARTRIGGER_MOCK_DISCOVERY_MISSES");if(misses&&discovery_calls<=std::strtoul(misses,nullptr,10))return {};}
  if(network)return {{"SIM/IP/020000000001","SIM","IP",true,(discovery_calls==1&&std::getenv("SOLARTRIGGER_MOCK_FIRST_IP_UNKNOWN"))?"":(discovery_calls>1&&std::getenv("SOLARTRIGGER_MOCK_RECONNECT_NEW_IP"))?"192.0.2.101":"192.0.2.1"},{"SIM/IP/020000000002","SIM","IP",true,"192.0.2.2"},{"SIM/IP/020000000003","SIM","IP",true,"192.0.2.3"},{"SIM/IP/020000000004","SIM","IP",true,"192.0.2.4"}};return {{"mock-a","SIMULATED CAMERA A","USB",false},{"mock-b","SIMULATED CAMERA B","Wi-Fi",false}};}
 std::string fingerprint(const Device&)override{return "MOCK-FINGERPRINT";}
 std::shared_ptr<Camera> connect(const Device&d,const Credentials&c)override{if(network&&(c.user!="test-user"||c.password!="test-password"||c.fingerprint!="MOCK-FINGERPRINT"))throw std::runtime_error("mock authentication rejected");return std::make_shared<Mock>(d);}
};
}
std::unique_ptr<Provider>make_mock(){return std::make_unique<MockProvider>();}
std::unique_ptr<Provider>make_mock_network(){return std::make_unique<MockProvider>(true);}
}
