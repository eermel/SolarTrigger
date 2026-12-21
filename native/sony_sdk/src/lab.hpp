#pragma once
#include <chrono>
#include <atomic>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>
#include <optional>
#include <map>
#include <mutex>
#include <fstream>
#include <stdexcept>
#include <functional>
namespace lab {
using Clock = std::chrono::steady_clock;
using Time = Clock::time_point;
using U64 = std::uint64_t;
extern std::atomic<bool> interrupted;
struct Property { std::string name; U64 value=0; bool readable=false, writable=false; std::vector<U64> choices; std::string text; unsigned type=0; std::vector<U64> range{}; std::vector<std::string> choice_texts{}; };
struct Device { std::string id, model, transport; bool auth=false; std::string ip_address{}; };
struct Credentials { std::string fingerprint, user, password; };
struct Event { std::string kind; U64 code=0; Time when=Clock::now(); };
struct State { bool connected=false; U64 generation=0, faults=0, captures=0; std::vector<Event> events; bool network_degraded=false; };
struct Zone { std::string date, area; bool daylight=false; };
class Camera {
public:
 virtual ~Camera()=default;
 virtual Device device() const=0;
 virtual State state() const=0;
 virtual std::vector<Property> properties()=0;
 virtual void set(const std::string&, U64)=0;
 // Provider-specific SDK enumerations, never inferred from a USB profile.
 virtual U64 manual_exposure_mode() const { throw std::runtime_error("manual exposure unavailable"); }
 virtual U64 pre_af_off() const { throw std::runtime_error("SDK Pre-AF OFF enumeration unavailable"); }
 virtual U64 daylight_white_balance() const { throw std::runtime_error("daylight white balance unavailable"); }
 virtual void release(bool down)=0;
 virtual void disconnect()=0;
 virtual void sync_date(U64 epoch)=0;
 virtual Zone read_zone()=0;
 virtual void set_zone(const Zone&)=0;
};
class Provider {
public:
 virtual ~Provider()=default;
 virtual std::vector<Device> discover()=0;
 virtual std::string fingerprint(const Device&)=0;
 virtual std::shared_ptr<Camera> connect(const Device&, const Credentials&)=0;
};
std::unique_ptr<Provider> make_mock();
std::unique_ptr<Provider> make_mock_network();
std::unique_ptr<Provider> make_sony();
struct Result { bool ok=false; unsigned expected=0, received=0; double first_ms=-1,last_ms=-1,ready_ms=-1,command_ms=-1; std::string status; std::vector<double> events_ms; bool release_attempted=false; U64 release_monotonic_ns=0; };
struct Stats { double mean=0,median=0,sd=0,p95=0,p99=0,max=0; };
struct Log { explicit Log(const std::string& path); void write(const std::string& id,const std::string& action,const std::string& message); void capture(const std::string& id,const Result& r); std::string path; private: std::mutex m; std::ofstream out, csv; };
Property property(Camera&,const std::string&);
U64 get(Camera&,const std::string&);
double set_verified(Camera&,const std::string&,U64,std::chrono::milliseconds timeout=std::chrono::seconds(5));
void prepare(Camera&,unsigned count);
Result capture(Camera&,unsigned count,std::chrono::milliseconds timeout=std::chrono::seconds(30),std::chrono::milliseconds quiet=std::chrono::milliseconds(400), const std::function<void(const State&)>& admission={}, bool pre_quiet=true, U64 focus_mode=1, U64 release_deadline_ns=0);
Stats stats(std::vector<double>);
U64 drive(unsigned count);
std::chrono::milliseconds capture_budget(U64 shutter,unsigned count,unsigned minimum_seconds=30);
std::string power_source(U64 level);
std::string utc_now();
std::string state_dir();
std::optional<Credentials> load_credentials(const std::string& id);
void save_credentials(const std::string& id,const Credentials& c);
void forget_credentials(const std::string& id);
Zone local_zone(std::string area,bool daylight);
}
