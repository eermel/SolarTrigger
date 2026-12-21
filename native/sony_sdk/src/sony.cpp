#include "lab.hpp"
#include "CameraRemote_SDK.h"
#include "CrDeviceProperty.h"
#include "focus_values.inc"
#include "media_values.inc"
#include "CrError.h"
#include "CrCommandData.h"
#include "ICrCameraObjectInfo.h"
#include "IDeviceCallback.h"
#include <algorithm>
#include <array>
#include <condition_variable>
#include <cstring>
#include <iomanip>
#include <sstream>
#include <thread>
#include <cctype>
#include <iostream>
#include <ctime>
namespace lab {
namespace {
using namespace SCRSDK;
static_assert(CrDrive_Continuous_Bracket_10Ev_7pics == 0x4031c, "Sony SDK BRK7 encoding mismatch");
static_assert(CrTimeShiftShooting_Off==1 && CrShutterType_ElectronicShutter==3 &&
              CrRAWFile_LossLess==2 && CrRAWFile_LossLessL==5 && CrRAWFile_Uncompression==0 &&
              CrFocus_MF==1 && CrFocus_AF_S==2 && CrAFWithShutter_Off==1 &&
              CrAFWithShutter_On==2 && CrLongExposureNR_Off==1, "Sony initialization encoding mismatch");
using namespace std::chrono_literals;
void checked(CrError e,const std::string& what){if(e!=CrError_None){std::ostringstream s;s<<what<<" SDK error 0x"<<std::hex<<static_cast<unsigned>(e);throw std::runtime_error(s.str());}}
const std::pair<unsigned,const char*> names[]={
#include "property_names.inc"
};
std::string pname(unsigned code){for(auto x:names)if(x.first==code)return x.second;std::ostringstream s;s<<"unknown_0x"<<std::hex<<code;return s.str();}
unsigned pcode(const std::string& name){for(auto x:names)if(name==x.second)return x.first;throw std::runtime_error("unknown property: "+name);}

Device info(const ICrCameraObjectInfo* p)
{
    if (!p)
        throw std::runtime_error("null camera object");

    std::string model = p->GetModel()
        ? p->GetModel() : "unknown";

    std::string transport = p->GetConnectionTypeName()
        ? p->GetConnectionTypeName() : "unknown";

    std::string lower = transport;

    std::transform(
        lower.begin(), lower.end(), lower.begin(),
        [](unsigned char c) { return std::tolower(c); }
    );

    const bool usb = lower.find("usb") != std::string::npos;
    const bool ip = lower == "ip";

    const char* raw_id = nullptr;

    if (ip) {
        raw_id = p->GetMACAddressChar();
    } else if (usb) {
        raw_id = reinterpret_cast<const char*>(p->GetId());
    } else {
        throw std::runtime_error(
            "unsupported camera transport: " + transport
        );
    }

    if (!raw_id || !*raw_id)
        throw std::runtime_error("empty camera identifier");

    std::string id(raw_id);

    if (id.size() > 256)
        throw std::runtime_error("invalid camera identifier");

    return {
        model + "/" + transport + "/" + id,
        model,
        transport,
        !usb,
        ip && p->GetIPAddressChar() ? p->GetIPAddressChar() : ""
    };
}
struct Enumeration {ICrEnumCameraObjectInfo* p=nullptr;Enumeration(){checked(EnumCameraObjects(&p,3),"discovery");}~Enumeration(){if(p)p->Release();}Enumeration(const Enumeration&)=delete;};
ICrCameraObjectInfo* find_device(Enumeration& en,const Device& d){if(en.p)for(CrInt32u i=0;i<en.p->GetCount();++i){auto p=en.p->GetCameraObjectInfo(i);if(info(p).id==d.id)return const_cast<ICrCameraObjectInfo*>(p);}throw std::runtime_error("camera no longer discoverable");}
struct Fingerprint {std::string value;CrInt32u length=0;std::array<char,128> data{};};
Fingerprint read_fp(ICrCameraObjectInfo* p){Fingerprint f;checked(GetFingerprint(p,f.data.data(),&f.length),"fingerprint");if(!f.length||f.length>f.data.size())throw std::runtime_error("invalid fingerprint length");f.value.assign(f.data.data(),f.length);while(!f.value.empty()&&f.value.back()==0)f.value.pop_back();if(f.value.empty()||f.value.find('\0')!=std::string::npos)throw std::runtime_error("invalid fingerprint");return f;}
// All callbacks record state only; no property calls or console I/O on SDK threads.
class Callback final:public IDeviceCallback{
public:
 mutable std::mutex m; std::condition_variable cv; State st; bool disconnected=false; bool ever_connected=false;
 State snapshot()const{std::lock_guard<std::mutex>l(m);return st;}
 void event_locked(std::string kind,U64 code,Time now){st.events.push_back({std::move(kind),code,now});if(st.events.size()>4096)st.events.erase(st.events.begin(),st.events.begin()+1024);cv.notify_all();}
 void event(std::string kind,U64 code=0){auto now=Clock::now();std::lock_guard<std::mutex>l(m);event_locked(std::move(kind),code,now);}
 void OnConnected(DeviceConnectionVersioin)override{auto t=Clock::now();std::lock_guard<std::mutex>l(m);st.connected=true;st.network_degraded=false;ever_connected=true;disconnected=false;++st.generation;event_locked("connected",0,t);}
 void OnDisconnected(CrInt32u error)override{auto t=Clock::now();std::lock_guard<std::mutex>l(m);st.connected=false;disconnected=true;++st.generation;event_locked("disconnected",error,t);}
 void OnError(CrInt32u error)override{auto t=Clock::now();std::lock_guard<std::mutex>l(m);++st.faults;event_locked("error",error,t);}
 void OnWarning(CrInt32u w)override{auto t=Clock::now();std::lock_guard<std::mutex>l(m);std::string kind="warning";if(w==CrNotify_Captured_Event){++st.captures;kind="capture";}else if(w==CrWarning_Connect_Reconnecting){st.connected=false;++st.generation;kind="reconnecting";}else if(w==CrWarning_Connect_Reconnected){st.connected=true;st.network_degraded=false;ever_connected=true;++st.generation;kind="reconnected";}else if(w==CrWarning_NetworkErrorOccurred){st.network_degraded=true;++st.faults;kind="network_error";}else if(w==CrWarning_NetworkErrorRecovered){st.network_degraded=false;kind="network_recovered";}else if(w==CrWarning_File_StorageFull){++st.faults;}event_locked(kind,w,t);}
 void OnWarningExt(CrInt32u w,CrInt32 p1,CrInt32 p2,CrInt32 p3)override{(void)p2;(void)p3;event("warning_ext_"+std::to_string(w),static_cast<CrInt32u>(p1));}
 void OnPropertyChanged()override{}
 void OnPropertyChangedCodes(CrInt32u,CrInt32u*)override{}
 void OnLvPropertyChanged()override{}
 void OnLvPropertyChangedCodes(CrInt32u,CrInt32u*)override{}
 void OnCompleteDownload(CrChar*,CrInt32u)override{event("download");}
 void OnCompleteOperation(CrInt32u,CrOperationResultData*) {} // No RequestOperation is issued in this application.
 void OnNotifyContentsTransfer(CrInt32u,CrContentHandle,CrChar*){}
 void OnNotifyFTPTransferResult(CrInt32u,CrInt32u,CrInt32u){}
 void OnNotifyRemoteTransferResult(CrInt32u,CrInt32u,CrChar*){}
 void OnNotifyRemoteTransferResult(CrInt32u,CrInt32u,CrInt8u*,CrInt64u){}
 void OnNotifyRemoteTransferContentsListChanged(CrInt32u,CrInt32u,CrInt32u){}
 void OnNotifyRemoteFirmwareUpdateResult(CrInt32u,const void*){}
 void OnReceivePlaybackTimeCode(CrInt32u){}
 void OnReceivePlaybackData(CrInt8u,CrInt32,CrInt8u*,CrInt64,CrInt64,CrInt32,CrInt32){}
 void OnNotifyMonitorUpdated(CrInt32u,CrInt32u){}
 void OnNotifyPostViewImage(CrChar*,CrInt32u){}
};
// Keep SDK and any unreleased callback alive until process exit if teardown is ambiguous.
struct Runtime {std::mutex m;bool unsafe=false;std::vector<std::shared_ptr<Callback>> retired;Runtime(){if(!Init())throw std::runtime_error("Sony SDK Init failed");}~Runtime(){if(!unsafe)Release();else {auto* intentionally_retained_until_exit=new std::vector<std::shared_ptr<Callback>>(std::move(retired));(void)intentionally_retained_until_exit;}}};
std::time_t parse_date(const std::string& date){std::tm tm{};std::istringstream s(date);s>>std::get_time(&tm,"%Y%m%dT%H%M%S");if(s.fail())throw std::runtime_error("invalid camera date format");return timegm(&tm);}
std::string utf16_ascii(const CrInt16u* p){if(!p)return {};auto n=p[0];if(n>2048)return "<string too long>";std::string s;for(unsigned i=1;i<=n&&p[i];++i){auto v=p[i];if(v>=32&&v<127)s+=static_cast<char>(v);else s+='?';}return s;}
class SonyCamera final: public Camera {
 Device d;std::shared_ptr<Runtime> runtime;std::shared_ptr<Callback> cb=std::make_shared<Callback>();CrDeviceHandle handle=0;std::mutex api;bool abandoned=false;bool release_needed=false;Credentials auth;Fingerprint fp;
 struct Props {CrDeviceHandle h;CrDeviceProperty* p=nullptr;CrInt32 n=0;explicit Props(CrDeviceHandle h_):h(h_){auto e=GetDeviceProperties(h,&p,&n);if(e!=CrError_None){if(p)ReleaseDeviceProperties(h,p);checked(e,"get properties");}}~Props(){if(p)ReleaseDeviceProperties(h,p);}};
 Property convert(const CrDeviceProperty& p){Property out;out.name=pname(p.GetCode());out.value=p.GetCurrentValue();out.readable=p.IsGetEnableCurrentValue();out.writable=p.IsSetEnableCurrentValue();out.type=static_cast<unsigned>(p.GetValueType());if(p.GetValueType()==CrDataType_STR){out.text=utf16_ascii(p.GetCurrentStr());return out;}unsigned width=0;switch(out.type&0x0f){case 1:width=1;break;case 2:width=2;break;case 3:width=4;break;case 4:width=8;break;default:break;}auto bytes=p.GetValueSize();auto ptr=p.GetValues();
 auto focus_name=[](U64 value)->std::string{
   switch(value){
    case CrFocus_MF: return "MF";
    case CrFocus_AF_S: return "AF-S";
    case CrFocus_AF_C: return "AF-C";
    case CrFocus_AF_A: return "AF-A";
    case CrFocus_DMF: return "DMF";
    case CrFocus_AF_D: return "AF-D";
    case CrFocus_PF: return "PF";
    default: return {};
   }
 };
 if(out.name=="MediaSLOT1_Status"||out.name=="MediaSLOT2_Status"||out.name=="MediaSLOT3_Status"){
   out.text="unknown";
#ifdef SOLARTRIGGER_SLOT_OK
   if(out.value==SOLARTRIGGER_SLOT_OK)out.text="present";
#endif
#ifdef SOLARTRIGGER_SLOT_NoCard
   if(out.value==SOLARTRIGGER_SLOT_NoCard)out.text="absent";
#endif
#ifdef SOLARTRIGGER_SLOT_CardError
   if(out.value==SOLARTRIGGER_SLOT_CardError)out.text="error";
#endif
#ifdef SOLARTRIGGER_SLOT_RecognizingOrLockedError
   if(out.value==SOLARTRIGGER_SLOT_RecognizingOrLockedError)out.text="error";
#endif
 }
 if(out.name=="FocusMode")out.text=focus_name(out.value);
 if(out.name=="ZoomDistanceUnitSetting"){
   if(out.value==CrZoomDistanceUnitSetting_mm)out.text="mm";
   else if(out.value==CrZoomDistanceUnitSetting_percent)out.text="percent";
 }
 if(out.name=="FNumber"&&(out.value==CrFnumber_IrisClose||out.value==CrFnumber_Unknown||out.value==CrFnumber_Nothing))out.text="unavailable";
 // Range values are three UInt32s (minimum, maximum, increment), not
 // a discrete set of permissible values.
 if(out.name=="ZoomDistance"&&p.GetValueType()==CrDataType_UInt32Range&&ptr&&bytes==3*sizeof(CrInt32u)){
   for(unsigned off=0;off<bytes;off+=sizeof(CrInt32u)){CrInt32u v=0;std::memcpy(&v,ptr+off,sizeof(v));out.range.push_back(v);}
 }
 if((out.type&0xf000)==0x2000&&width&&ptr&&bytes%width==0&&bytes/width<=4096){for(unsigned off=0;off<bytes;off+=width){U64 val=0;std::memcpy(&val,ptr+off,width);out.choices.push_back(val);
 if(out.name=="FocusMode"){auto label=focus_name(val);if(!label.empty())out.choice_texts.push_back(label);}
 }}return out;}
 void ensure(){{std::lock_guard<std::mutex>l(runtime->m);if(runtime->unsafe)throw std::runtime_error("SDK lifecycle uncertain; restart lab");}if(!handle||abandoned||!cb->snapshot().connected)throw std::runtime_error("camera not connected");}
 void abandon(){std::lock_guard<std::mutex>l(runtime->m);runtime->unsafe=true;runtime->retired.push_back(cb);abandoned=true;}
 void set_raw(const std::string& n,U64 v){Props a(handle);auto code=pcode(n);for(CrInt32 i=0;i<a.n;++i){auto& p=a.p[i];if(p.GetCode()!=code)continue;if(!p.IsSetEnableCurrentValue())throw std::runtime_error("not writable: "+n);if(p.GetValueType()==CrDataType_STR)throw std::runtime_error("string write unsupported");auto q=convert(p);if(!q.choices.empty()&&std::find(q.choices.begin(),q.choices.end(),v)==q.choices.end())throw std::runtime_error("unsupported value: "+n);CrDeviceProperty write;write.SetCode(code);write.SetValueType(p.GetValueType());write.SetCurrentValue(v);checked(SetDeviceProperty(handle,&write),"set "+n);return;}throw std::runtime_error("property missing: "+n);}
 bool supports_zone(){Props a(handle);for(CrInt32 i=0;i<a.n;++i)if(pname(a.p[i].GetCode())=="AreaTimeZoneSettingVersion")return true;return false;}
 void wait_warning(Time start,const State& base,CrInt32u success,std::vector<CrInt32u> failure){auto deadline=Clock::now()+10s;std::unique_lock<std::mutex>l(cb->m);while(Clock::now()<deadline){for(const auto&e:cb->st.events)if(e.when>=start&&e.kind=="warning"){if(e.code==success)return;if(std::find(failure.begin(),failure.end(),e.code)!=failure.end())throw std::runtime_error("SDK rejected date/time operation");}if(!cb->st.connected||cb->st.generation!=base.generation||cb->st.faults!=base.faults)throw std::runtime_error("connection interrupted during date/time operation");cb->cv.wait_until(l,deadline);}throw std::runtime_error("date/time callback timeout; result unknown");}
 // The extended timezone callback's result fields must be interpreted using 2.02 documentation.
 // Do not infer success from the synchronous enqueue result. Request fresh data for readback.
 void wait_ext(Time start,const State& base,CrInt32u code){auto deadline=Clock::now()+10s;auto key="warning_ext_"+std::to_string(code);std::unique_lock<std::mutex>l(cb->m);while(Clock::now()<deadline){for(const auto&e:cb->st.events)if(e.when>=start&&e.kind==key)return;if(!cb->st.connected||cb->st.generation!=base.generation||cb->st.faults!=base.faults)throw std::runtime_error("connection interrupted during timezone operation");cb->cv.wait_until(l,deadline);}throw std::runtime_error("timezone callback timeout");}
 Zone read_zone_locked(){if(!supports_zone())throw std::runtime_error("timezone API not advertised by camera");auto base=cb->snapshot();auto t=Clock::now();checked(RequestTimeZoneSetting(handle),"request timezone");wait_ext(t,base,CrWarningExt_RequestTimeZoneSetting);CrTimeZoneSetting z{};checked(GetTimeZoneSetting(handle,z),"get timezone");if(z.dateTimeSetting.exists!=CrTimeZoneSettingExists_True||z.areaSetting.exists!=CrTimeZoneSettingExists_True||z.daylightSetting.exists!=CrTimeZoneSettingExists_True)throw std::runtime_error("incomplete timezone readback");return {std::string(reinterpret_cast<const char*>(z.dateTimeSetting.dateTime),strnlen(reinterpret_cast<const char*>(z.dateTimeSetting.dateTime),sizeof(z.dateTimeSetting.dateTime))),std::string(reinterpret_cast<const char*>(z.areaSetting.area),strnlen(reinterpret_cast<const char*>(z.areaSetting.area),sizeof(z.areaSetting.area))),z.daylightSetting.daylight==CrDaylightSavings_On};}
public:
 SonyCamera(Device d_,std::shared_ptr<Runtime> r):d(std::move(d_)),runtime(std::move(r)){}
 ~SonyCamera()override{try{disconnect();}catch(...){if(!abandoned)abandon();}}
 void open(ICrCameraObjectInfo* p,const Credentials& c){auth=c;if(d.auth){fp=read_fp(p);if(auth.fingerprint!=fp.value||auth.user.empty()||auth.password.empty())throw std::runtime_error("fingerprint mismatch or missing credentials; connection refused");}auto err=Connect(p,cb.get(),&handle,CrSdkControlMode_Remote,CrReconnecting_ON,d.auth?auth.user.c_str():nullptr,d.auth?auth.password.c_str():nullptr,d.auth?fp.data.data():nullptr,d.auth?fp.length:0);if(err!=CrError_None){if(handle)abandon();checked(err,"connect");}std::unique_lock<std::mutex>l(cb->m);if(!cb->cv.wait_for(l,90s,[&]{return cb->st.connected||cb->st.faults||cb->disconnected;})){l.unlock();abandon();throw std::runtime_error("connection timeout; restart lab before another attempt");}if(!cb->st.connected){l.unlock();if(handle)abandon();throw std::runtime_error("connection rejected; check credentials/camera, restart lab before retry");}}
 U64 manual_exposure_mode()const override{return CrExposure_M_Manual;}
 U64 pre_af_off()const override{
#ifdef SOLARTRIGGER_PRE_AF_OFF
    return SOLARTRIGGER_PRE_AF_OFF;
#else
    return Camera::pre_af_off();
#endif
 }
 U64 daylight_white_balance()const override{return CrWhiteBalance_Daylight;}
 Device device()const override{return d;}
 State state()const override{return cb->snapshot();}
 std::vector<Property>properties()override{std::lock_guard<std::mutex>l(api);ensure();Props a(handle);std::vector<Property> out;for(CrInt32 i=0;i<a.n;++i)out.push_back(convert(a.p[i]));return out;}
 void set(const std::string& n,U64 value)override{std::lock_guard<std::mutex>l(api);ensure();set_raw(n,value);}
 void release(bool down)override{std::lock_guard<std::mutex>l(api);ensure();if(down)release_needed=true;checked(SendCommand(handle,CrCommandId_Release,down?CrCommandParam_Down:CrCommandParam_Up),"release");if(!down)release_needed=false;}
 void disconnect()override{std::lock_guard<std::mutex>l(api);if(!handle||abandoned)return;if(release_needed&&cb->snapshot().connected){try{checked(SendCommand(handle,CrCommandId_Release,CrCommandParam_Up),"release up");release_needed=false;}catch(...){}}bool already=false;{std::lock_guard<std::mutex>k(cb->m);already=cb->disconnected;}if(!already){auto e=Disconnect(handle);if(e!=CrError_None){abandon();checked(e,"disconnect");}std::unique_lock<std::mutex>k(cb->m);if(!cb->cv.wait_for(k,15s,[&]{return cb->disconnected;})){k.unlock();abandon();throw std::runtime_error("disconnect callback timeout; restart lab");}}auto e=ReleaseDevice(handle);if(e!=CrError_None){abandon();checked(e,"release device");}handle=0;}
 void sync_date(U64 epoch)override{std::lock_guard<std::mutex>l(api);ensure();auto base=cb->snapshot();auto t=Clock::now();set_raw("DateTime_Settings",epoch);wait_warning(t,base,CrWarning_DateTime_Setting_Result_OK,{CrWarning_DateTime_Setting_Result_Invalid,CrWarning_DateTime_Setting_Result_Parameter_Error,CrWarning_DateTime_Setting_Result_Exclusion_Error,CrWarning_DateTime_Setting_Result_System_Error});}
 Zone read_zone()override{std::lock_guard<std::mutex>l(api);ensure();return read_zone_locked();}
 void set_zone(const Zone& z)override{std::lock_guard<std::mutex>l(api);ensure();if(!supports_zone())throw std::runtime_error("timezone API not advertised by camera");CrTimeZoneSetting setting{};if(z.date.size()>sizeof(setting.dateTimeSetting.dateTime)||z.area.size()>sizeof(setting.areaSetting.area))throw std::runtime_error("timezone field too long");setting.dateTimeSetting.exists=CrTimeZoneSettingExists_True;std::memcpy(setting.dateTimeSetting.dateTime,z.date.data(),z.date.size());setting.areaSetting.exists=CrTimeZoneSettingExists_True;std::memcpy(setting.areaSetting.area,z.area.data(),z.area.size());setting.daylightSetting.exists=CrTimeZoneSettingExists_True;setting.daylightSetting.daylight=z.daylight?CrDaylightSavings_On:CrDaylightSavings_Off;auto base=cb->snapshot();auto t=Clock::now();checked(SetTimeZoneSetting(handle,setting),"set timezone");wait_ext(t,base,CrWarningExt_SetTimeZoneSetting);auto actual=read_zone_locked();if(actual.area!=z.area||actual.daylight!=z.daylight||parse_date(actual.date)-parse_date(z.date)<-2||parse_date(actual.date)-parse_date(z.date)>std::chrono::duration_cast<std::chrono::seconds>(Clock::now()-t).count()+3)throw std::runtime_error("timezone readback mismatch");}
};

class SonyProvider final : public Provider {
    std::shared_ptr<Runtime> runtime =
        std::make_shared<Runtime>();

    std::unique_ptr<Enumeration> enumeration;

    void guard()
    {
        std::lock_guard<std::mutex> l(runtime->m);

        if (runtime->unsafe)
            throw std::runtime_error(
                "SDK lifecycle uncertain; restart the lab"
            );
    }

    ICrCameraObjectInfo* lookup(const Device& d)
    {
        if (!enumeration)
            throw std::runtime_error("run discover first");

        return find_device(*enumeration, d);
    }

public:
    std::vector<Device> discover() override
    {
        guard();

        auto next = std::make_unique<Enumeration>();
        std::vector<Device> out;

        if (next->p) {
            for (CrInt32u i = 0;
                 i < next->p->GetCount(); ++i) {
                out.push_back(
                    info(next->p->GetCameraObjectInfo(i))
                );
            }
        }

        enumeration = std::move(next);
        return out;
    }

    std::string fingerprint(const Device& d) override
    {
        guard();
        return read_fp(lookup(d)).value;
    }

    std::shared_ptr<Camera> connect(
        const Device& d,
        const Credentials& c
    ) override
    {
        guard();

        auto camera =
            std::make_shared<SonyCamera>(d, runtime);

        camera->open(lookup(d), c);
        return camera;
    }
};

}
std::unique_ptr<Provider>make_sony(){return std::make_unique<SonyProvider>();}
}
