// SPDX-License-Identifier: MIT
// Original implementation of a deliberately bounded ODBC 3 driver over libpq.
#include "dugres/odbc.h"
#include <libpq-fe.h>
#include <algorithm>
#include <array>
#include <charconv>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <limits>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <unordered_map>
#include <utility>
#include <vector>

namespace {
struct Failure { std::string state, message; };
[[noreturn]] void bad(std::string state, std::string message) { throw Failure{std::move(state),std::move(message)}; }
[[noreturn]] void unsupported() { bad("HYC00", "This optional ODBC feature is not implemented by the Dugres driver"); }
struct Diag { std::string state, message; SQLINTEGER native=0; };
struct Handle {
  explicit Handle(SQLSMALLINT t, Handle* p=nullptr): type(t), parent(p) {}
  virtual ~Handle() = default;
  SQLSMALLINT type;
  Handle* parent;
  std::vector<Diag> diag;
  SQLRETURN last=SQL_SUCCESS;
  SQLSMALLINT diag_cursor=0;
};
struct Env final: Handle { Env():Handle(SQL_HANDLE_ENV) {} SQLINTEGER version=0; };
struct Conn final: Handle {
  explicit Conn(Env* e):Handle(SQL_HANDLE_DBC,e) {}
  ~Conn() override { if (pg) PQfinish(pg); }
  PGconn* pg=nullptr;
  bool autocommit=true, readonly=false;
  SQLUINTEGER timeout=0, isolation=SQL_TXN_READ_COMMITTED;
  std::string dsn;
};
struct Binding { SQLSMALLINT type=SQL_C_CHAR, sql_type=SQL_VARCHAR; SQLPOINTER data=nullptr; SQLLEN size=0; SQLLEN* indicator=nullptr; };
struct Stmt final: Handle {
  explicit Stmt(Conn* c):Handle(SQL_HANDLE_STMT,c) {}
  ~Stmt() override { if (result) PQclear(result); }
  Conn* conn() const { return static_cast<Conn*>(parent); }
  PGresult* result=nullptr;
  std::string query;
  SQLSMALLINT param_count=0;
  bool prepared=false, executed=false;
  int row=-1;
  SQLLEN affected=0;
  SQLULEN maxrows=0;
  SQLULEN* rows_fetched=nullptr;
  SQLUSMALLINT* row_status=nullptr;
  std::map<SQLUSMALLINT,Binding> params, columns;
  std::map<SQLUSMALLINT,size_t> offsets;
};
std::recursive_mutex mutex;
std::unordered_map<SQLHANDLE,std::unique_ptr<Handle>> handles;
Handle* find(SQLHANDLE h, SQLSMALLINT t) { auto it=handles.find(h); return it!=handles.end() && it->second->type==t ? it->second.get():nullptr; }
template<class T,class F> SQLRETURN api(SQLHANDLE raw, SQLSMALLINT type, F&& f, bool clear=true) noexcept {
  std::lock_guard guard(mutex);
  auto* h=static_cast<T*>(find(raw,type));
  if (!h) return SQL_INVALID_HANDLE;
  if (clear) {h->diag.clear();h->diag_cursor=0;}
  SQLRETURN rc;
  try { rc=f(*h); }
  catch(const Failure& e) { h->diag.push_back({e.state,e.message}); rc=SQL_ERROR; }
  catch(const std::bad_alloc&) { h->diag.push_back({"HY001","Memory allocation failed"}); rc=SQL_ERROR; }
  catch(...) { h->diag.push_back({"HY000","Unexpected driver error"}); rc=SQL_ERROR; }
  if(clear) h->last=rc;
  return rc;
}
void truncation(Handle& h) { h.diag.push_back({"01004","String or binary data was truncated"}); }
std::string narrow(const SQLCHAR* s, SQLLEN n) {
  if (!s) { if(n>0) bad("HY009","Null input pointer"); return {}; }
  if (n==SQL_NTS) return reinterpret_cast<const char*>(s);
  if (n<0) bad("HY090","Invalid string length");
  return {reinterpret_cast<const char*>(s),static_cast<size_t>(n)};
}
void append_utf8(std::string& out, uint32_t cp) {
  if(cp<=0x7f) out.push_back(static_cast<char>(cp));
  else if(cp<=0x7ff) { out.push_back(static_cast<char>(0xc0|(cp>>6))); out.push_back(static_cast<char>(0x80|(cp&63))); }
  else if(cp<=0xffff) { out.push_back(static_cast<char>(0xe0|(cp>>12))); out.push_back(static_cast<char>(0x80|((cp>>6)&63))); out.push_back(static_cast<char>(0x80|(cp&63))); }
  else { out.push_back(static_cast<char>(0xf0|(cp>>18))); out.push_back(static_cast<char>(0x80|((cp>>12)&63))); out.push_back(static_cast<char>(0x80|((cp>>6)&63))); out.push_back(static_cast<char>(0x80|(cp&63))); }
}
std::string wide(const SQLWCHAR* s, SQLLEN n) {
  if(!s) { if(n>0) bad("HY009","Null input pointer"); return {}; }
  size_t count=0;
  if(n==SQL_NTS) { while(s[count]) ++count; }
  else if(n<0) bad("HY090","Invalid string length");
  else count=static_cast<size_t>(n);
  std::string out;
  for(size_t i=0;i<count;++i) {
    uint32_t cp=s[i];
    if(cp>=0xd800 && cp<=0xdbff) { if(i+1==count || s[i+1]<0xdc00 || s[i+1]>0xdfff) bad("22018","Invalid UTF-16 input"); cp=0x10000+((cp-0xd800)<<10)+(s[++i]-0xdc00); }
    else if(cp>=0xdc00 && cp<=0xdfff) bad("22018","Invalid UTF-16 input");
    append_utf8(out,cp);
  }
  return out;
}
std::u16string utf16(std::string_view s) {
  std::u16string out;
  for(size_t i=0;i<s.size();) {
    uint32_t cp=static_cast<unsigned char>(s[i++]); unsigned count=0; uint32_t minimum=0;
    if(cp>=0xc2 && cp<=0xdf) { count=1; cp&=31; minimum=0x80; }
    else if(cp>=0xe0 && cp<=0xef) { count=2; cp&=15; minimum=0x800; }
    else if(cp>=0xf0 && cp<=0xf4) { count=3; cp&=7; minimum=0x10000; }
    else if(cp>=0x80) bad("22018","Invalid UTF-8 returned by server");
    for(unsigned j=0;j<count;++j) { if(i==s.size() || (static_cast<unsigned char>(s[i])&0xc0)!=0x80) bad("22018","Invalid UTF-8 returned by server"); cp=(cp<<6)|(static_cast<unsigned char>(s[i++])&63); }
    if(cp<minimum || cp>0x10ffff || (cp>=0xd800 && cp<=0xdfff)) bad("22018","Invalid UTF-8 returned by server");
    if(cp<0x10000) out.push_back(static_cast<char16_t>(cp));
    else { cp-=0x10000; out.push_back(static_cast<char16_t>(0xd800+(cp>>10))); out.push_back(static_cast<char16_t>(0xdc00+(cp&1023))); }
  }
  return out;
}
template<class Len> SQLRETURN out_text(Handle& h, std::string_view s, void* output, SQLLEN capacity, Len* length, bool w=false, bool byte_length=false, bool diagnostics=false) {
  if(capacity<0) bad("HY090","Invalid output buffer length");
  std::u16string u;
  if(w) u=utf16(s);
  size_t units=w?u.size():s.size();
  size_t length_units=units*(w && byte_length?2:1);
  if(length) *length=static_cast<Len>(std::min(length_units,static_cast<size_t>(std::numeric_limits<Len>::max())));
  size_t cap=static_cast<size_t>(capacity)/(w && byte_length?2:1);
  if(!output) return SQL_SUCCESS;
  size_t copy=cap?std::min(units,cap-1):0;
  if(w && copy && copy<u.size() && u[copy-1]>=0xd800 && u[copy-1]<=0xdbff) --copy;
  if(cap) {
    if(w) { std::memcpy(output,u.data(),copy*2); static_cast<SQLWCHAR*>(output)[copy]=0; }
    else { std::memcpy(output,s.data(),copy); static_cast<char*>(output)[copy]=0; }
  }
  if(copy<units) { if(!diagnostics) truncation(h); return SQL_SUCCESS_WITH_INFO; }
  return SQL_SUCCESS;
}
std::string lower(std::string s) { for(char& c:s) if(c>='A' && c<='Z') c=static_cast<char>(c-'A'+'a'); return s; }
std::string trim(std::string s) { auto a=s.find_first_not_of(" \t\r\n"); if(a==std::string::npos) return {}; return s.substr(a,s.find_last_not_of(" \t\r\n")-a+1); }
void connected(Conn& c) { if(!c.pg || PQstatus(c.pg)!=CONNECTION_OK) bad("08003","Connection is not open"); }
[[noreturn]] void pg_error(PGresult* r, PGconn* c) {
  const char* rawstate=r?PQresultErrorField(r,PG_DIAG_SQLSTATE):nullptr;
  std::string state=rawstate?rawstate:"08001";
  std::string message=r?PQresultErrorMessage(r):PQerrorMessage(c);
  if(r) PQclear(r);
  bad(state,trim(message));
}
void command(Conn& c,const char* sql) { PGresult* r=PQexec(c.pg,sql); if(!r || PQresultStatus(r)!=PGRES_COMMAND_OK) pg_error(r,c.pg); PQclear(r); }
void close_result(Stmt& s) { if(s.result) PQclear(s.result); s.result=nullptr; s.row=-1; s.affected=0; s.offsets.clear(); s.executed=false; }
// PostgreSQL lexical states, including nested comments, E strings and dollar quotes.
std::pair<std::string,SQLSMALLINT> markers(std::string_view text) {
  if(text.find('\0')!=std::string_view::npos)bad("42000","SQL text contains a null byte");
  std::string out;
  unsigned count=0;
  auto ident=[](char c){return (c>='a'&&c<='z')||(c>='A'&&c<='Z')||(c>='0'&&c<='9')||c=='_'||static_cast<unsigned char>(c)>=128;};
  for(size_t i=0;i<text.size();) {
    if(text[i]=='\0') bad("42000","SQL text contains a null byte");
    if(text[i]=='\'' || text[i]=='"') {
      char quote=text[i]; bool escape=quote=='\'' && i>0 && (text[i-1]=='E'||text[i-1]=='e') && (i<2||!ident(text[i-2]));
      out+=text[i++]; bool ended=false;
      while(i<text.size()) { char c=text[i++]; out+=c; if(escape && c=='\\' && i<text.size()) {out+=text[i++];continue;} if(c==quote) {if(i<text.size()&&text[i]==quote) out+=text[i++];else {ended=true;break;}} }
      if(!ended) bad("42000","Unterminated SQL quoted string or identifier");
    } else if(i+1<text.size()&&text[i]=='-'&&text[i+1]=='-') {
      do {out+=text[i];} while(++i<text.size()&&text[i]!='\n');
    } else if(i+1<text.size()&&text[i]=='/'&&text[i+1]=='*') {
      unsigned depth=1; out+="/*"; i+=2;
      while(i<text.size()&&depth) {if(i+1<text.size()&&text.substr(i,2)=="/*") {++depth;out+="/*";i+=2;} else if(i+1<text.size()&&text.substr(i,2)=="*/") {--depth;out+="*/";i+=2;} else out+=text[i++];}
      if(depth) bad("42000","Unterminated SQL comment");
    } else if(text[i]=='$'&&(i==0||!ident(text[i-1]))) {
      size_t end=i+1;
      if(end<text.size()&&text[end]>='0'&&text[end]<='9') bad("HYC00","Native positional parameters are unsupported; use ODBC question-mark parameters");
      while(end<text.size()&&(ident(text[end])&&!(end==i+1&&text[end]>='0'&&text[end]<='9'))) ++end;
      if(end<text.size()&&text[end]=='$') {std::string tag(text.substr(i,end-i+1));size_t close=text.find(tag,end+1);if(close==std::string_view::npos) bad("42000","Unterminated dollar-quoted SQL string");out.append(text.substr(i,close+tag.size()-i));i=close+tag.size();}
      else out+=text[i++];
    } else if(text[i]=='?') {if(++count>32767) bad("54000","Too many parameters");out+='$';out+=std::to_string(count);++i;}
    else out+=text[i++];
  }
  return {std::move(out),static_cast<SQLSMALLINT>(count)};
}
using Settings=std::map<std::string,std::string>;
Settings ini_dsn(const std::string& dsn) {
  std::vector<std::string> files;
  const char* sys=std::getenv("ODBCSYSINI"); files.emplace_back(std::string(sys?sys:"/etc")+"/odbc.ini");
  if(const char* home=std::getenv("HOME")) files.emplace_back(std::string(home)+"/.odbc.ini");
  if(const char* ini=std::getenv("ODBCINI")) files.emplace_back(ini);
  Settings result;
  for(const auto& path:files) {std::ifstream in(path);std::string line,section;while(std::getline(in,line)) {line=trim(line);if(line.empty()||line[0]==';'||line[0]=='#') continue;if(line.front()=='['&&line.back()==']') section=trim(line.substr(1,line.size()-2));else if(lower(section)==lower(dsn)) {auto eq=line.find('=');if(eq!=std::string::npos) result[lower(trim(line.substr(0,eq)))]=trim(line.substr(eq+1));}}}
  return result;
}
Settings connection_settings(std::string_view input) {
  Settings result;
  size_t i=0;
  while(i<input.size()) {
    while(i<input.size()&&(input[i]==';'||input[i]==' ')) ++i;
    if(i==input.size()) break;
    auto eq=input.find('=',i); if(eq==std::string_view::npos) bad("IM012","Invalid connection string attribute");
    std::string key=lower(trim(std::string(input.substr(i,eq-i)))); i=eq+1;
    while(i<input.size()&&input[i]==' ') ++i;
    std::string value;
    if(i<input.size()&&input[i]=='{') {++i;bool ended=false;while(i<input.size()) {char c=input[i++];if(c=='}') {if(i<input.size()&&input[i]=='}') {value+='}';++i;}else {ended=true;break;}}else value+=c;}if(!ended) bad("IM012","Unclosed connection string brace");while(i<input.size()&&input[i]==' ') ++i;if(i<input.size()&&input[i]!=';') bad("IM012","Unexpected text after connection string brace");}
    else {auto end=input.find(';',i);if(end==std::string_view::npos)end=input.size();value=trim(std::string(input.substr(i,end-i)));i=end;}
    result[key]=std::move(value);
  }
  if(auto d=result.find("dsn");d!=result.end()) {Settings inherited=ini_dsn(d->second);if(inherited.empty()) bad("IM002","Data source name not found in odbc.ini");for(auto& [key,value]:result) inherited[key]=value;return inherited;}
  return result;
}
void connect(Conn& c,const std::string& input) {
  if(c.pg) bad("08002","Connection is already open");
  if(input.find('\0')!=std::string::npos)bad("IM012","Connection string contains a null byte");
  // Explicit libpq strings/URIs are useful for embedding and test harnesses.
  bool raw=input.starts_with("postgresql://")||input.starts_with("postgres://")||(input.find(';')==std::string::npos && (input.starts_with("host=")||input.starts_with("dbname=")||input.starts_with("service=")));
  std::unique_ptr<PGconn,decltype(&PQfinish)> pg(nullptr,PQfinish);
  if(raw) pg.reset(PQconnectdb(input.c_str()));
  else {
    auto settings=connection_settings(input);
    Settings pq;
    static const std::map<std::string,std::string> names={{"server","host"},{"servername","host"},{"host","host"},{"port","port"},{"database","dbname"},{"dbname","dbname"},{"uid","user"},{"username","user"},{"user","user"},{"pwd","password"},{"password","password"},{"sslmode","sslmode"},{"sslrootcert","sslrootcert"},{"sslcert","sslcert"},{"sslkey","sslkey"},{"applicationname","application_name"},{"application_name","application_name"},{"connect_timeout","connect_timeout"},{"service","service"},{"options","options"}};
    for(const auto& [key,value]:settings) {if(key=="dsn") {c.dsn=value;continue;}if(key=="driver"||key=="description")continue;auto it=names.find(key);if(it==names.end()) bad("HYC00","Unsupported connection attribute: "+key);pq[it->second]=value;}
    if(c.timeout) pq["connect_timeout"]=std::to_string(c.timeout);
    pq["client_encoding"]="UTF8";
    pq["application_name"]=pq.contains("application_name")?pq["application_name"]:"dugres-odbc";
    std::vector<const char*> keys,values;
    for(const auto& [key,value]:pq) {keys.push_back(key.c_str());values.push_back(value.c_str());}keys.push_back(nullptr);values.push_back(nullptr);
    pg.reset(PQconnectdbParams(keys.data(),values.data(),0));
  }
  if(!pg) bad("HY001","libpq connection allocation failed");
  if(PQstatus(pg.get())!=CONNECTION_OK) bad("08001",trim(PQerrorMessage(pg.get())));
  if(PQsetClientEncoding(pg.get(),"UTF8")!=0) bad("08001","Unable to set UTF-8 client encoding");
  c.pg=pg.release();
  try { command(c,"SET standard_conforming_strings = on; SET DateStyle = ISO; SET IntervalStyle = iso_8601"); if(c.readonly) command(c,"SET default_transaction_read_only = on");
    if(c.isolation==SQL_TXN_READ_UNCOMMITTED)command(c,"SET default_transaction_isolation = 'read uncommitted'");
    else if(c.isolation==SQL_TXN_REPEATABLE_READ)command(c,"SET default_transaction_isolation = 'repeatable read'");
    else if(c.isolation==SQL_TXN_SERIALIZABLE)command(c,"SET default_transaction_isolation = 'serializable'"); }
  catch(...) {PQfinish(c.pg);c.pg=nullptr;throw;}
}
SQLRETURN prepare(Stmt& s,std::string input) {
  connected(*s.conn()); close_result(s);s.prepared=false;s.query.clear();s.param_count=0;
  auto parsed=markers(input);s.query=std::move(parsed.first);s.param_count=parsed.second;s.prepared=true;
  return SQL_SUCCESS;
}
Oid param_oid(SQLSMALLINT type) {
  switch(type) {case SQL_CHAR:case SQL_VARCHAR:case SQL_LONGVARCHAR:case SQL_WCHAR:case SQL_WVARCHAR:case SQL_WLONGVARCHAR:return 25;case SQL_SMALLINT:case SQL_TINYINT:return 21;case SQL_INTEGER:return 23;case SQL_BIGINT:return 20;case SQL_REAL:return 700;case SQL_FLOAT:case SQL_DOUBLE:return 701;case SQL_DECIMAL:case SQL_NUMERIC:return 1700;case SQL_BIT:return 16;case SQL_BINARY:case SQL_VARBINARY:case SQL_LONGVARBINARY:return 17;case SQL_TYPE_DATE:return 1082;case SQL_TYPE_TIME:return 1083;case SQL_TYPE_TIMESTAMP:return 1114;default:unsupported();}
}
SQLSMALLINT default_c(SQLSMALLINT sql) {switch(sql) {case SQL_SMALLINT:return SQL_C_SSHORT;case SQL_INTEGER:return SQL_C_SLONG;case SQL_BIGINT:return SQL_C_SBIGINT;case SQL_REAL:return SQL_C_FLOAT;case SQL_FLOAT:case SQL_DOUBLE:return SQL_C_DOUBLE;case SQL_BIT:return SQL_C_BIT;case SQL_BINARY:case SQL_VARBINARY:case SQL_LONGVARBINARY:return SQL_C_BINARY;case SQL_WCHAR:case SQL_WVARCHAR:case SQL_WLONGVARCHAR:return SQL_C_WCHAR;case SQL_TYPE_DATE:return SQL_C_TYPE_DATE;case SQL_TYPE_TIME:return SQL_C_TYPE_TIME;case SQL_TYPE_TIMESTAMP:return SQL_C_TYPE_TIMESTAMP;default:return SQL_C_CHAR;}}
bool supported_c(SQLSMALLINT t) {switch(t) {case SQL_C_DEFAULT:case SQL_C_CHAR:case SQL_C_WCHAR:case SQL_C_BINARY:case SQL_C_BIT:case SQL_C_SHORT:case SQL_C_SSHORT:case SQL_C_USHORT:case SQL_C_LONG:case SQL_C_SLONG:case SQL_C_ULONG:case SQL_C_STINYINT:case SQL_C_UTINYINT:case SQL_C_SBIGINT:case SQL_C_UBIGINT:case SQL_C_FLOAT:case SQL_C_DOUBLE:case SQL_C_TYPE_DATE:case SQL_C_TYPE_TIME:case SQL_C_TYPE_TIMESTAMP:return true;default:return false;}}
template<class T> std::string number(SQLPOINTER p) {T value;std::memcpy(&value,p,sizeof(value));if constexpr(std::is_floating_point_v<T>) {char buf[128];auto result=std::to_chars(buf,buf+sizeof(buf),value,std::chars_format::general,std::numeric_limits<T>::max_digits10);if(result.ec!=std::errc())bad("22003","Numeric parameter out of range");return {buf,result.ptr};}else return std::to_string(value);}
std::string param_value(const Binding& b, int& format, int& length) {
  SQLSMALLINT t=b.type==SQL_C_DEFAULT?default_c(b.sql_type):b.type;
  SQLLEN indicator=b.indicator?*b.indicator:SQL_NTS;
  if(indicator==SQL_DATA_AT_EXEC||indicator<=SQL_LEN_DATA_AT_EXEC_OFFSET) unsupported();
  if(!b.data) bad("HY009","Null parameter value pointer");
  std::string result;
  switch(t) {
    case SQL_C_CHAR:result=narrow(static_cast<SQLCHAR*>(b.data),indicator);break;
    case SQL_C_WCHAR:if(indicator>=0 && indicator%2)bad("HY090","UTF-16 byte length must be even");result=wide(static_cast<SQLWCHAR*>(b.data),indicator>=0?indicator/2:indicator);break;
    case SQL_C_BINARY:if(indicator<0) {if(b.indicator)bad("HY090","Invalid binary parameter length");indicator=b.size;}if(indicator<0||indicator>std::numeric_limits<int>::max())bad("HY090","Invalid binary parameter length");format=1;result.assign(static_cast<char*>(b.data),static_cast<size_t>(indicator));break;
    case SQL_C_SHORT:case SQL_C_SSHORT:result=number<int16_t>(b.data);break;
    case SQL_C_USHORT:result=number<uint16_t>(b.data);break;
    case SQL_C_LONG:case SQL_C_SLONG:result=number<int32_t>(b.data);break;
    case SQL_C_ULONG:result=number<uint32_t>(b.data);break;
    case SQL_C_STINYINT:result=number<int8_t>(b.data);break;
    case SQL_C_UTINYINT:result=number<uint8_t>(b.data);break;
    case SQL_C_SBIGINT:result=number<int64_t>(b.data);break;
    case SQL_C_UBIGINT:result=number<uint64_t>(b.data);break;
    case SQL_C_FLOAT:result=number<float>(b.data);break;
    case SQL_C_DOUBLE:result=number<double>(b.data);break;
    case SQL_C_BIT:result=*static_cast<uint8_t*>(b.data)?"true":"false";break;
    case SQL_C_TYPE_DATE: {auto& d=*static_cast<SQL_DATE_STRUCT*>(b.data);char buf[48];std::snprintf(buf,sizeof(buf),"%04d-%02u-%02u",d.year,d.month,d.day);result=buf;break;}
    case SQL_C_TYPE_TIME: {auto& d=*static_cast<SQL_TIME_STRUCT*>(b.data);char buf[48];std::snprintf(buf,sizeof(buf),"%02u:%02u:%02u",d.hour,d.minute,d.second);result=buf;break;}
    case SQL_C_TYPE_TIMESTAMP: {auto& d=*static_cast<SQL_TIMESTAMP_STRUCT*>(b.data);if(d.fraction>=1000000000)bad("22008","Invalid timestamp fraction");char buf[96];std::snprintf(buf,sizeof(buf),"%04d-%02u-%02u %02u:%02u:%02u.%09u",d.year,d.month,d.day,d.hour,d.minute,d.second,d.fraction);result=buf;break;}
    default:unsupported();
  }
  if(!format && result.find('\0')!=std::string::npos) bad("22018","Text parameter contains a null byte");
  if(result.size()>static_cast<size_t>(std::numeric_limits<int>::max()))bad("HY090","Parameter too long");
  length=static_cast<int>(result.size());return result;
}
void ensure_description(Stmt& s) {
  if(s.result || !s.prepared) return;
  connected(*s.conn());
  PGresult* prepared=PQprepare(s.conn()->pg,"",s.query.c_str(),s.param_count,nullptr);
  if(!prepared || PQresultStatus(prepared)!=PGRES_COMMAND_OK) pg_error(prepared,s.conn()->pg);
  PQclear(prepared);
  PGresult* described=PQdescribePrepared(s.conn()->pg,"");
  if(!described || PQresultStatus(described)!=PGRES_COMMAND_OK) pg_error(described,s.conn()->pg);
  s.result=described;
}
SQLRETURN execute(Stmt& s) {
  auto& c=*s.conn();connected(c);if(!s.prepared)bad("HY010","Statement has not been prepared");close_result(s);
  std::vector<std::string> storage(static_cast<size_t>(s.param_count));
  std::vector<const char*> values(storage.size());std::vector<int> lengths(storage.size()),formats(storage.size());std::vector<Oid> types(storage.size());
  for(size_t i=0;i<storage.size();++i) {auto it=s.params.find(static_cast<SQLUSMALLINT>(i+1));if(it==s.params.end())bad("07002","Not all parameters are bound");auto& b=it->second;types[i]=param_oid(b.sql_type);if(b.indicator&&*b.indicator==SQL_NULL_DATA)values[i]=nullptr;else {storage[i]=param_value(b,formats[i],lengths[i]);values[i]=storage[i].c_str();}}
  if(!c.autocommit && PQtransactionStatus(c.pg)==PQTRANS_IDLE)command(c,"BEGIN");
  auto* result=PQexecParams(c.pg,s.query.c_str(),s.param_count,types.data(),values.data(),lengths.data(),formats.data(),0);
  if(!result)pg_error(nullptr,c.pg);
  auto status=PQresultStatus(result);
  if(status!=PGRES_TUPLES_OK && status!=PGRES_COMMAND_OK) {if(status==PGRES_COPY_IN||status==PGRES_COPY_OUT||status==PGRES_COPY_BOTH) {if(status==PGRES_COPY_IN)PQputCopyEnd(c.pg,"ODBC COPY is unsupported");else {char* data=nullptr;while(PQgetCopyData(c.pg,&data,0)>0)PQfreemem(data);}PQclear(result);while((result=PQgetResult(c.pg)))PQclear(result);unsupported();}pg_error(result,c.pg);}
  s.result=result;s.executed=true;
  const char* affected=PQcmdTuples(result);s.affected=(affected&&*affected)?std::strtoll(affected,nullptr,10):0;
  return SQL_SUCCESS;
}
struct Type {SQLSMALLINT sql;SQLULEN size;SQLSMALLINT scale;const char* name;};
Type pg_type(Oid oid,int mod=-1) {
  switch(oid) {
    case 16:return {SQL_BIT,1,0,"bool"};case 20:return {SQL_BIGINT,19,0,"int8"};case 21:return {SQL_SMALLINT,5,0,"int2"};case 23:return {SQL_INTEGER,10,0,"int4"};case 26:return {SQL_BIGINT,10,0,"oid"};
    case 700:return {SQL_REAL,7,0,"float4"};case 701:return {SQL_DOUBLE,15,0,"float8"};case 1700:return {SQL_NUMERIC,mod>=4?static_cast<SQLULEN>(((mod-4)>>16)&65535):38,static_cast<SQLSMALLINT>(mod>=4?(mod-4)&65535:0),"numeric"};
    case 1082:return {SQL_TYPE_DATE,10,0,"date"};case 1083:return {SQL_TYPE_TIME,15,6,"time"};case 1114:return {SQL_TYPE_TIMESTAMP,26,6,"timestamp"};case 1184:return {SQL_VARCHAR,35,0,"timestamptz"};case 1266:return {SQL_VARCHAR,24,0,"timetz"};
    case 17:return {SQL_VARBINARY,0,0,"bytea"};case 1042:return {SQL_CHAR,mod>=4?static_cast<SQLULEN>(mod-4):0,0,"bpchar"};case 1043:return {SQL_VARCHAR,mod>=4?static_cast<SQLULEN>(mod-4):0,0,"varchar"};case 25:return {SQL_LONGVARCHAR,0,0,"text"};case 2950:return {SQL_CHAR,36,0,"uuid"};case 114:return {SQL_LONGVARCHAR,0,0,"json"};case 3802:return {SQL_LONGVARCHAR,0,0,"jsonb"};default:return {SQL_LONGVARCHAR,0,0,"unknown"};
  }
}
int column(Stmt& s,SQLUSMALLINT n) {ensure_description(s);if(!s.result)bad("HY010","Statement has no result");if(n<1||n>PQnfields(s.result))bad("07009","Invalid column number");return static_cast<int>(n-1);}
template<class T> void numeric_output(std::string_view text,void* output,SQLLEN* length) {
  T value{};
  auto result=std::from_chars(text.data(),text.data()+text.size(),value);
  if(result.ec==std::errc::result_out_of_range)bad("22003","Numeric value out of range");
  if(result.ec!=std::errc()||result.ptr!=text.data()+text.size())bad("22018","Invalid numeric conversion");
  if(output)std::memcpy(output,&value,sizeof(value));
  if(length)*length=sizeof(value);
}
SQLRETURN get_data(Stmt& s,SQLUSMALLINT n,SQLSMALLINT target,SQLPOINTER output,SQLLEN capacity,SQLLEN* length,bool bound=false) {
  int col=column(s,n);
  if(!s.executed||s.row<0||s.row>=PQntuples(s.result))bad("24000","Cursor is not positioned on a row");
  if(capacity<0)bad("HY090","Negative buffer length");
  size_t& offset=s.offsets[n];
  if(offset==std::numeric_limits<size_t>::max())return SQL_NO_DATA;
  if(PQgetisnull(s.result,s.row,col)) {if(!length)bad("22002","Indicator pointer required for NULL data");*length=SQL_NULL_DATA;offset=std::numeric_limits<size_t>::max();return SQL_SUCCESS;}
  Type type=pg_type(PQftype(s.result,col),PQfmod(s.result,col));if(target==SQL_C_DEFAULT)target=default_c(type.sql);
  std::string_view text(PQgetvalue(s.result,s.row,col),static_cast<size_t>(PQgetlength(s.result,s.row,col)));
  if(target==SQL_C_CHAR||target==SQL_C_WCHAR||target==SQL_C_BINARY) {
    std::string bytes;
    std::u16string u;
    size_t unit=target==SQL_C_WCHAR?2:1;
    const char* data=text.data();size_t total=text.size();
    if(target==SQL_C_WCHAR) {u=utf16(text);data=reinterpret_cast<const char*>(u.data());total=u.size()*2;if(capacity%2)bad("HY090","UTF-16 buffer length must be even");}
    else if(target==SQL_C_BINARY && PQftype(s.result,col)==17) {size_t count=0;unsigned char* binary=PQunescapeBytea(reinterpret_cast<const unsigned char*>(text.data()),&count);if(!binary)bad("HY001","Binary conversion allocation failed");bytes.assign(reinterpret_cast<char*>(binary),count);PQfreemem(binary);data=bytes.data();total=bytes.size();}
    if(offset>total)offset=total;
    size_t remaining=total-offset;
    if(length)*length=static_cast<SQLLEN>(remaining);
    if(!output)return SQL_SUCCESS;
    size_t available=static_cast<size_t>(capacity);if(target!=SQL_C_BINARY)available=available>=unit?available-unit:0;
    size_t copy=std::min(remaining,available);
    if(unit==2) {copy-=copy%2; if(copy&&offset+copy<total) {uint16_t last;std::memcpy(&last,data+offset+copy-2,2);if(last>=0xd800&&last<=0xdbff)copy-=2;}}
    if(copy)std::memcpy(output,data+offset,copy);
    if(target!=SQL_C_BINARY && static_cast<size_t>(capacity)>=unit)std::memset(static_cast<char*>(output)+copy,0,unit);
    offset+=copy;
    if(copy<remaining) {truncation(s);return SQL_SUCCESS_WITH_INFO;}
    offset=std::numeric_limits<size_t>::max();return SQL_SUCCESS;
  }
  if(!output)bad("HY009","Null fixed-size output pointer");
  switch(target) {
    case SQL_C_SHORT:case SQL_C_SSHORT:numeric_output<int16_t>(text,output,length);break;
    case SQL_C_USHORT:numeric_output<uint16_t>(text,output,length);break;
    case SQL_C_LONG:case SQL_C_SLONG:numeric_output<int32_t>(text,output,length);break;
    case SQL_C_ULONG:numeric_output<uint32_t>(text,output,length);break;
    case SQL_C_STINYINT:numeric_output<int8_t>(text,output,length);break;
    case SQL_C_UTINYINT:numeric_output<uint8_t>(text,output,length);break;
    case SQL_C_SBIGINT:numeric_output<int64_t>(text,output,length);break;
    case SQL_C_UBIGINT:numeric_output<uint64_t>(text,output,length);break;
    case SQL_C_FLOAT:numeric_output<float>(text,output,length);break;
    case SQL_C_DOUBLE:numeric_output<double>(text,output,length);break;
    case SQL_C_BIT: {uint8_t bit;if(text=="t"||text=="true"||text=="1")bit=1;else if(text=="f"||text=="false"||text=="0")bit=0;else bad("22018","Invalid boolean conversion");std::memcpy(output,&bit,1);if(length)*length=1;break;}
    case SQL_C_TYPE_DATE: {SQL_DATE_STRUCT d{};unsigned m=0,day=0;int year=0,used=0;if(std::sscanf(text.data(),"%d-%u-%u%n",&year,&m,&day,&used)!=3||used!=static_cast<int>(text.size())||year<1||year>32767||m<1||m>12||day<1||day>31)bad("22018","Invalid date conversion");d.year=static_cast<int16_t>(year);d.month=static_cast<uint16_t>(m);d.day=static_cast<uint16_t>(day);std::memcpy(output,&d,sizeof(d));if(length)*length=sizeof(d);break;}
    case SQL_C_TYPE_TIME: {SQL_TIME_STRUCT d{};unsigned h=0,m=0,sec=0;int used=0;if(std::sscanf(text.data(),"%u:%u:%u%n",&h,&m,&sec,&used)!=3||used!=static_cast<int>(text.size())||h>23||m>59||sec>59)bad("22018","Invalid time conversion");d.hour=static_cast<uint16_t>(h);d.minute=static_cast<uint16_t>(m);d.second=static_cast<uint16_t>(sec);std::memcpy(output,&d,sizeof(d));if(length)*length=sizeof(d);break;}
    case SQL_C_TYPE_TIMESTAMP: {SQL_TIMESTAMP_STRUCT d{};int year=0,used=0;unsigned mo=0,day=0,h=0,m=0,sec=0;if(std::sscanf(text.data(),"%d-%u-%u %u:%u:%u%n",&year,&mo,&day,&h,&m,&sec,&used)!=6||year<1||year>32767||mo<1||mo>12||day<1||day>31||h>23||m>59||sec>59)bad("22018","Invalid timestamp conversion");std::string_view tail=text.substr(static_cast<size_t>(used));uint32_t fraction=0;if(!tail.empty()) {if(tail[0]!='.'||tail.size()>10)bad("22018","Invalid timestamp conversion");unsigned places=0;for(char c:tail.substr(1)) {if(c<'0'||c>'9')bad("22018","Invalid timestamp conversion");fraction=fraction*10+static_cast<unsigned>(c-'0');++places;}while(places++<9)fraction*=10;}d.year=static_cast<int16_t>(year);d.month=static_cast<uint16_t>(mo);d.day=static_cast<uint16_t>(day);d.hour=static_cast<uint16_t>(h);d.minute=static_cast<uint16_t>(m);d.second=static_cast<uint16_t>(sec);d.fraction=fraction;std::memcpy(output,&d,sizeof(d));if(length)*length=sizeof(d);break;}
    default:unsupported();
  }
  if(!bound)offset=std::numeric_limits<size_t>::max();
  return SQL_SUCCESS;
}
SQLRETURN fetch(Stmt& s) {
  if(!s.executed||!s.result||PQnfields(s.result)==0)bad("24000","Statement has no open cursor");
  s.offsets.clear();if(s.rows_fetched)*s.rows_fetched=0;if(s.row_status)*s.row_status=SQL_ROW_NOROW;
  if(s.row+1>=PQntuples(s.result)||(s.maxrows&&static_cast<SQLULEN>(s.row+1)>=s.maxrows)) {s.row=PQntuples(s.result);return SQL_NO_DATA;}
  ++s.row;SQLRETURN rc=SQL_SUCCESS;
  for(auto& [n,b]:s.columns) {SQLRETURN r=get_data(s,n,b.type,b.data,b.size,b.indicator,true);if(r==SQL_SUCCESS_WITH_INFO)rc=r;}
  s.offsets.clear();if(s.rows_fetched)*s.rows_fetched=1;if(s.row_status)*s.row_status=rc==SQL_SUCCESS?SQL_ROW_SUCCESS:SQL_ROW_SUCCESS_WITH_INFO;
  return rc;
}
} // namespace

#define FN(name,args) extern "C" DUGRES_ODBC_API SQLRETURN SQL_API name args
FN(SQLAllocHandle,(SQLSMALLINT type,SQLHANDLE parent,SQLHANDLE* output)) {
  std::lock_guard guard(mutex);
  if(!output)return SQL_ERROR;
  *output=nullptr;
  try {
    std::unique_ptr<Handle> h;
    if(type==SQL_HANDLE_ENV) {if(parent)return SQL_INVALID_HANDLE;h=std::make_unique<Env>();}
    else if(type==SQL_HANDLE_DBC) {auto* e=static_cast<Env*>(find(parent,SQL_HANDLE_ENV));if(!e)return SQL_INVALID_HANDLE;e->diag.clear();if(!e->version){e->diag.push_back({"HY010","Set SQL_ATTR_ODBC_VERSION before allocating a connection"});return SQL_ERROR;}h=std::make_unique<Conn>(e);}
    else if(type==SQL_HANDLE_STMT) {auto* c=static_cast<Conn*>(find(parent,SQL_HANDLE_DBC));if(!c)return SQL_INVALID_HANDLE;c->diag.clear();if(!c->pg){c->diag.push_back({"08003","Connection is not open"});return SQL_ERROR;}h=std::make_unique<Stmt>(c);}
    else {auto* p=find(parent,SQL_HANDLE_DBC);if(!p)return SQL_INVALID_HANDLE;p->diag={{"HYC00","Explicit descriptors are unsupported"}};return SQL_ERROR;}
    SQLHANDLE raw=h.get();handles.emplace(raw,std::move(h));*output=raw;return SQL_SUCCESS;
  } catch(...) {return SQL_ERROR;}
}
FN(SQLFreeHandle,(SQLSMALLINT type,SQLHANDLE raw)) {
  std::lock_guard guard(mutex);Handle* h=find(raw,type);if(!h)return SQL_INVALID_HANDLE;h->diag.clear();
  for(auto& [key,child]:handles) { (void)key; if(child->parent==h) {h->diag.push_back({"HY010","Free child handles first"});return SQL_ERROR;} }
  if(type==SQL_HANDLE_DBC && static_cast<Conn*>(h)->pg) {h->diag.push_back({"HY010","Disconnect before freeing a connection"});return SQL_ERROR;}
  handles.erase(raw);return SQL_SUCCESS;
}
FN(SQLAllocEnv,(SQLHENV* output)) {auto rc=SQLAllocHandle(SQL_HANDLE_ENV,nullptr,output);if(SQL_SUCCEEDED(rc))SQLSetEnvAttr(*output,SQL_ATTR_ODBC_VERSION,reinterpret_cast<SQLPOINTER>(SQL_OV_ODBC3),0);return rc;}
FN(SQLAllocConnect,(SQLHENV e,SQLHDBC* c)) {return SQLAllocHandle(SQL_HANDLE_DBC,e,c);}
FN(SQLAllocStmt,(SQLHDBC c,SQLHSTMT* s)) {return SQLAllocHandle(SQL_HANDLE_STMT,c,s);}
FN(SQLFreeEnv,(SQLHENV e)) {return SQLFreeHandle(SQL_HANDLE_ENV,e);}
FN(SQLFreeConnect,(SQLHDBC c)) {return SQLFreeHandle(SQL_HANDLE_DBC,c);}
FN(SQLSetEnvAttr,(SQLHENV raw,SQLINTEGER attr,SQLPOINTER value,SQLINTEGER)) {
  if(!raw && attr==SQL_ATTR_CONNECTION_POOLING)return reinterpret_cast<uintptr_t>(value)==SQL_CP_OFF?SQL_SUCCESS:SQL_ERROR;
  return api<Env>(raw,SQL_HANDLE_ENV,[&](Env& e)->SQLRETURN {auto v=reinterpret_cast<uintptr_t>(value);if(attr==SQL_ATTR_ODBC_VERSION) {if(v!=SQL_OV_ODBC3&&v!=SQL_OV_ODBC3_80)bad("HYC00","Only ODBC 3 is supported");for(auto& [key,h]:handles){(void)key;if(h->parent==&e)bad("HY010","Connections are already allocated");}e.version=static_cast<SQLINTEGER>(v);return SQL_SUCCESS;}unsupported();});
}
FN(SQLGetEnvAttr,(SQLHENV raw,SQLINTEGER attr,SQLPOINTER value,SQLINTEGER,SQLINTEGER* length)) {return api<Env>(raw,SQL_HANDLE_ENV,[&](Env& e)->SQLRETURN {if(attr!=SQL_ATTR_ODBC_VERSION)unsupported();if(!value)bad("HY009","Null attribute output pointer");*static_cast<SQLINTEGER*>(value)=e.version;if(length)*length=sizeof(SQLINTEGER);return SQL_SUCCESS;});}
namespace {
SQLRETURN end_transaction(Conn& c,SQLSMALLINT completion) {if(completion!=SQL_COMMIT&&completion!=SQL_ROLLBACK)bad("HY012","Invalid transaction operation");connected(c);if(PQtransactionStatus(c.pg)!=PQTRANS_IDLE)command(c,completion==SQL_COMMIT?"COMMIT":"ROLLBACK");return SQL_SUCCESS;}
SQLRETURN set_connect_attr(Conn& c,SQLINTEGER attr,SQLPOINTER value,SQLINTEGER length,bool w) {
  auto v=reinterpret_cast<uintptr_t>(value);
  switch(attr) {
    case SQL_ATTR_AUTOCOMMIT:if(v!=SQL_AUTOCOMMIT_OFF&&v!=SQL_AUTOCOMMIT_ON)bad("HY024","Invalid autocommit mode");if(v==SQL_AUTOCOMMIT_ON&&!c.autocommit&&c.pg)end_transaction(c,SQL_COMMIT);c.autocommit=v==SQL_AUTOCOMMIT_ON;return SQL_SUCCESS;
    case SQL_ATTR_LOGIN_TIMEOUT:if(v>std::numeric_limits<SQLUINTEGER>::max())bad("HY024","Invalid login timeout");if(c.pg)bad("HY011","Connection is already open");c.timeout=static_cast<SQLUINTEGER>(v);return SQL_SUCCESS;
    case SQL_ATTR_TXN_ISOLATION:{const char* sql=nullptr;switch(v){case SQL_TXN_READ_UNCOMMITTED:sql="SET default_transaction_isolation='read uncommitted'";break;case SQL_TXN_READ_COMMITTED:sql="SET default_transaction_isolation='read committed'";break;case SQL_TXN_REPEATABLE_READ:sql="SET default_transaction_isolation='repeatable read'";break;case SQL_TXN_SERIALIZABLE:sql="SET default_transaction_isolation='serializable'";break;default:bad("HY024","Invalid transaction isolation");}if(c.pg){if(PQtransactionStatus(c.pg)!=PQTRANS_IDLE)bad("25000","Cannot change isolation during a transaction");command(c,sql);}c.isolation=static_cast<SQLUINTEGER>(v);return SQL_SUCCESS;}
    case SQL_ATTR_ACCESS_MODE:if(v>1)bad("HY024","Invalid access mode");if(c.pg){if(PQtransactionStatus(c.pg)!=PQTRANS_IDLE)bad("25000","Cannot change access mode during a transaction");command(c,v==SQL_MODE_READ_ONLY?"SET default_transaction_read_only=on":"SET default_transaction_read_only=off");}c.readonly=v==SQL_MODE_READ_ONLY;return SQL_SUCCESS;
    case SQL_ATTR_ASYNC_ENABLE:if(v!=SQL_ASYNC_ENABLE_OFF)unsupported();return SQL_SUCCESS;
    case SQL_ATTR_CURRENT_CATALOG:{std::string db=w?wide(static_cast<SQLWCHAR*>(value),length>=0?length/2:length):narrow(static_cast<SQLCHAR*>(value),length);connected(c);if(db!=PQdb(c.pg))unsupported();return SQL_SUCCESS;}
    default:unsupported();
  }
}
SQLRETURN get_connect_attr(Conn& c,SQLINTEGER attr,SQLPOINTER value,SQLINTEGER capacity,SQLINTEGER* length,bool w) {
  if(attr==SQL_ATTR_CURRENT_CATALOG) {connected(c);return out_text(c,PQdb(c.pg),value,capacity,length,w,true);}
  if(!value)bad("HY009","Null attribute output pointer");
  SQLUINTEGER v;
  switch(attr) {case SQL_ATTR_AUTOCOMMIT:v=c.autocommit?SQL_AUTOCOMMIT_ON:SQL_AUTOCOMMIT_OFF;break;case SQL_ATTR_LOGIN_TIMEOUT:v=c.timeout;break;case SQL_ATTR_TXN_ISOLATION:v=c.isolation;break;case SQL_ATTR_ACCESS_MODE:v=c.readonly?SQL_MODE_READ_ONLY:SQL_MODE_READ_WRITE;break;case SQL_ATTR_CONNECTION_DEAD:v=c.pg&&PQstatus(c.pg)==CONNECTION_OK?SQL_CD_FALSE:SQL_CD_TRUE;break;case SQL_ATTR_ASYNC_ENABLE:v=SQL_ASYNC_ENABLE_OFF;break;default:unsupported();}
  std::memcpy(value,&v,sizeof(v));if(length)*length=sizeof(v);return SQL_SUCCESS;
}
SQLRETURN set_stmt_attr(Stmt& s,SQLINTEGER attr,SQLPOINTER value) {
  auto v=reinterpret_cast<uintptr_t>(value);
  switch(attr) {
    case SQL_ATTR_MAX_ROWS:s.maxrows=v;return SQL_SUCCESS;
    case SQL_ATTR_ROW_ARRAY_SIZE:case SQL_ATTR_PARAMSET_SIZE:if(v!=1)unsupported();return SQL_SUCCESS;
    case SQL_ATTR_ROW_BIND_TYPE:if(v!=SQL_BIND_BY_COLUMN)unsupported();return SQL_SUCCESS;
    case SQL_ATTR_ROWS_FETCHED_PTR:s.rows_fetched=static_cast<SQLULEN*>(value);return SQL_SUCCESS;
    case SQL_ATTR_ROW_STATUS_PTR:s.row_status=static_cast<SQLUSMALLINT*>(value);return SQL_SUCCESS;
    case SQL_ATTR_CURSOR_TYPE:if(v!=SQL_CURSOR_FORWARD_ONLY)unsupported();return SQL_SUCCESS;
    case SQL_ATTR_CONCURRENCY:if(v!=SQL_CONCUR_READ_ONLY)unsupported();return SQL_SUCCESS;
    case SQL_ATTR_QUERY_TIMEOUT:case SQL_ATTR_ASYNC_ENABLE:case SQL_ATTR_MAX_LENGTH:if(v!=0)unsupported();return SQL_SUCCESS;
    default:unsupported();
  }
}
SQLRETURN get_stmt_attr(Stmt& s,SQLINTEGER attr,SQLPOINTER value,SQLINTEGER* length) {
  if(!value)bad("HY009","Null attribute output pointer");
  switch(attr) {
    case SQL_ATTR_ROWS_FETCHED_PTR:*static_cast<SQLULEN**>(value)=s.rows_fetched;if(length)*length=sizeof(SQLPOINTER);break;
    case SQL_ATTR_ROW_STATUS_PTR:*static_cast<SQLUSMALLINT**>(value)=s.row_status;if(length)*length=sizeof(SQLPOINTER);break;
    case SQL_ATTR_MAX_ROWS:case SQL_ATTR_ROW_ARRAY_SIZE:case SQL_ATTR_PARAMSET_SIZE:case SQL_ATTR_ROW_BIND_TYPE:case SQL_ATTR_MAX_LENGTH:{SQLULEN v=attr==SQL_ATTR_MAX_ROWS?s.maxrows:(attr==SQL_ATTR_ROW_ARRAY_SIZE||attr==SQL_ATTR_PARAMSET_SIZE?1:0);std::memcpy(value,&v,sizeof(v));if(length)*length=sizeof(v);break;}
    case SQL_ATTR_CURSOR_TYPE:case SQL_ATTR_CONCURRENCY:case SQL_ATTR_QUERY_TIMEOUT:case SQL_ATTR_ASYNC_ENABLE:{SQLUINTEGER v=attr==SQL_ATTR_CONCURRENCY?SQL_CONCUR_READ_ONLY:0;std::memcpy(value,&v,sizeof(v));if(length)*length=sizeof(v);break;}
    default:unsupported();
  }
  return SQL_SUCCESS;
}
std::string brace(std::string s) {std::string out="{";for(char c:s){out+=c;if(c=='}')out+='}';}return out+'}';}
SQLRETURN driver_connect(Conn& c,const std::string& input,void* output,SQLSMALLINT capacity,SQLSMALLINT* length,SQLUSMALLINT completion,bool w) {
  if(completion!=SQL_DRIVER_NOPROMPT)unsupported();
  if(capacity<0)bad("HY090","Invalid output length");
  connect(c,input);
  std::string effective="DRIVER={Dugres};SERVER="+brace(PQhost(c.pg))+";PORT="+brace(PQport(c.pg))+";DATABASE="+brace(PQdb(c.pg))+";UID="+brace(PQuser(c.pg))+";";
  return out_text(c,effective,output,capacity,length,w);
}
SQLRETURN connect_dsn(Conn& c,std::string dsn,std::string user,std::string password) {
  std::string input="DSN="+brace(dsn)+";";if(!user.empty())input+="UID="+brace(user)+";";if(!password.empty())input+="PWD="+brace(password)+";";connect(c,input);return SQL_SUCCESS;
}
}
FN(SQLSetConnectAttr,(SQLHDBC c,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n)) {return api<Conn>(c,SQL_HANDLE_DBC,[&](Conn& h){return set_connect_attr(h,a,v,n,false);});}
FN(SQLSetConnectAttrA,(SQLHDBC c,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n)) {return SQLSetConnectAttr(c,a,v,n);}
FN(SQLSetConnectAttrW,(SQLHDBC c,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n)) {return api<Conn>(c,SQL_HANDLE_DBC,[&](Conn& h){return set_connect_attr(h,a,v,n,true);});}
FN(SQLGetConnectAttr,(SQLHDBC c,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n,SQLINTEGER* l)) {return api<Conn>(c,SQL_HANDLE_DBC,[&](Conn& h){return get_connect_attr(h,a,v,n,l,false);});}
FN(SQLGetConnectAttrA,(SQLHDBC c,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n,SQLINTEGER* l)) {return SQLGetConnectAttr(c,a,v,n,l);}
FN(SQLGetConnectAttrW,(SQLHDBC c,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n,SQLINTEGER* l)) {return api<Conn>(c,SQL_HANDLE_DBC,[&](Conn& h){return get_connect_attr(h,a,v,n,l,true);});}
FN(SQLSetStmtAttr,(SQLHSTMT s,SQLINTEGER a,SQLPOINTER v,SQLINTEGER)) {return api<Stmt>(s,SQL_HANDLE_STMT,[&](Stmt& h){return set_stmt_attr(h,a,v);});}
FN(SQLSetStmtAttrA,(SQLHSTMT s,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n)) {return SQLSetStmtAttr(s,a,v,n);}
FN(SQLSetStmtAttrW,(SQLHSTMT s,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n)) {return SQLSetStmtAttr(s,a,v,n);}
FN(SQLGetStmtAttr,(SQLHSTMT s,SQLINTEGER a,SQLPOINTER v,SQLINTEGER,SQLINTEGER* l)) {return api<Stmt>(s,SQL_HANDLE_STMT,[&](Stmt& h){return get_stmt_attr(h,a,v,l);});}
FN(SQLGetStmtAttrA,(SQLHSTMT s,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n,SQLINTEGER* l)) {return SQLGetStmtAttr(s,a,v,n,l);}
FN(SQLGetStmtAttrW,(SQLHSTMT s,SQLINTEGER a,SQLPOINTER v,SQLINTEGER n,SQLINTEGER* l)) {return SQLGetStmtAttr(s,a,v,n,l);}
FN(SQLDriverConnect,(SQLHDBC raw,SQLPOINTER,SQLCHAR* input,SQLSMALLINT n,SQLCHAR* output,SQLSMALLINT cap,SQLSMALLINT* len,SQLUSMALLINT completion)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn& c){return driver_connect(c,narrow(input,n),output,cap,len,completion,false);});}
FN(SQLDriverConnectA,(SQLHDBC c,SQLPOINTER w,SQLCHAR* i,SQLSMALLINT n,SQLCHAR* o,SQLSMALLINT z,SQLSMALLINT* l,SQLUSMALLINT p)) {return SQLDriverConnect(c,w,i,n,o,z,l,p);}
FN(SQLDriverConnectW,(SQLHDBC raw,SQLPOINTER,SQLWCHAR* input,SQLSMALLINT n,SQLWCHAR* output,SQLSMALLINT cap,SQLSMALLINT* len,SQLUSMALLINT completion)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn& c){return driver_connect(c,wide(input,n),output,cap,len,completion,true);});}
FN(SQLConnect,(SQLHDBC raw,SQLCHAR* d,SQLSMALLINT dn,SQLCHAR* u,SQLSMALLINT un,SQLCHAR* p,SQLSMALLINT pn)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn& c){return connect_dsn(c,narrow(d,dn),narrow(u,un),narrow(p,pn));});}
FN(SQLConnectA,(SQLHDBC c,SQLCHAR* d,SQLSMALLINT dn,SQLCHAR* u,SQLSMALLINT un,SQLCHAR* p,SQLSMALLINT pn)) {return SQLConnect(c,d,dn,u,un,p,pn);}
FN(SQLConnectW,(SQLHDBC raw,SQLWCHAR* d,SQLSMALLINT dn,SQLWCHAR* u,SQLSMALLINT un,SQLWCHAR* p,SQLSMALLINT pn)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn& c){return connect_dsn(c,wide(d,dn),wide(u,un),wide(p,pn));});}
FN(SQLDisconnect,(SQLHDBC raw)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn& c)->SQLRETURN {connected(c);for(auto& [key,h]:handles){(void)key;if(h->parent==&c)close_result(*static_cast<Stmt*>(h.get()));}PQfinish(c.pg);c.pg=nullptr;return SQL_SUCCESS;});}
FN(SQLPrepare,(SQLHSTMT raw,SQLCHAR* text,SQLINTEGER n)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return prepare(s,narrow(text,n));});}
FN(SQLPrepareA,(SQLHSTMT s,SQLCHAR* t,SQLINTEGER n)) {return SQLPrepare(s,t,n);}
FN(SQLPrepareW,(SQLHSTMT raw,SQLWCHAR* text,SQLINTEGER n)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return prepare(s,wide(text,n));});}
FN(SQLExecute,(SQLHSTMT raw)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return execute(s);});}
FN(SQLExecDirect,(SQLHSTMT raw,SQLCHAR* text,SQLINTEGER n)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){prepare(s,narrow(text,n));return execute(s);});}
FN(SQLExecDirectA,(SQLHSTMT s,SQLCHAR* t,SQLINTEGER n)) {return SQLExecDirect(s,t,n);}
FN(SQLExecDirectW,(SQLHSTMT raw,SQLWCHAR* text,SQLINTEGER n)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){prepare(s,wide(text,n));return execute(s);});}
FN(SQLBindParameter,(SQLHSTMT raw,SQLUSMALLINT n,SQLSMALLINT mode,SQLSMALLINT ctype,SQLSMALLINT sqltype,SQLULEN,SQLSMALLINT,SQLPOINTER value,SQLLEN size,SQLLEN* indicator)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s)->SQLRETURN {if(!n)bad("07009","Invalid parameter number");if(mode!=SQL_PARAM_INPUT)unsupported();if(!supported_c(ctype))bad("HY003","Unsupported C parameter type");param_oid(sqltype);if(size<0)bad("HY090","Invalid parameter buffer length");s.params[n]={ctype,sqltype,value,size,indicator};return SQL_SUCCESS;});}
FN(SQLBindCol,(SQLHSTMT raw,SQLUSMALLINT n,SQLSMALLINT type,SQLPOINTER value,SQLLEN size,SQLLEN* indicator)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s)->SQLRETURN {if(!n)unsupported();if(!supported_c(type))bad("HY003","Unsupported C column type");if(size<0)bad("HY090","Invalid column buffer length");if(!value)s.columns.erase(n);else s.columns[n]={type,SQL_VARCHAR,value,size,indicator};return SQL_SUCCESS;});}
FN(SQLNumParams,(SQLHSTMT raw,SQLSMALLINT* count)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s)->SQLRETURN {if(!count)bad("HY009","Null parameter-count pointer");if(!s.prepared)bad("HY010","Statement has not been prepared");*count=s.param_count;return SQL_SUCCESS;});}
FN(SQLDescribeParam,(SQLHSTMT raw,SQLUSMALLINT,SQLSMALLINT*,SQLULEN*,SQLSMALLINT*,SQLSMALLINT*)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt&)->SQLRETURN {unsupported();});}
FN(SQLFetch,(SQLHSTMT raw)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return fetch(s);});}
FN(SQLFetchScroll,(SQLHSTMT raw,SQLSMALLINT direction,SQLLEN offset)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s)->SQLRETURN {if(direction!=SQL_FETCH_NEXT||offset!=0)unsupported();return fetch(s);});}
FN(SQLGetData,(SQLHSTMT raw,SQLUSMALLINT n,SQLSMALLINT target,SQLPOINTER output,SQLLEN capacity,SQLLEN* length)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return get_data(s,n,target,output,capacity,length);});}
FN(SQLNumResultCols,(SQLHSTMT raw,SQLSMALLINT* count)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s)->SQLRETURN {if(!count)bad("HY009","Null column-count pointer");ensure_description(s);*count=s.result?static_cast<SQLSMALLINT>(PQnfields(s.result)):0;return SQL_SUCCESS;});}
FN(SQLRowCount,(SQLHSTMT raw,SQLLEN* count)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s)->SQLRETURN {if(!count)bad("HY009","Null row-count pointer");*count=s.affected;return SQL_SUCCESS;});}
FN(SQLMoreResults,(SQLHSTMT raw)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s)->SQLRETURN {close_result(s);return SQL_NO_DATA;});}
FN(SQLCloseCursor,(SQLHSTMT raw)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s)->SQLRETURN {if(!s.result||!PQnfields(s.result))bad("24000","Statement has no open cursor");close_result(s);return SQL_SUCCESS;});}
FN(SQLFreeStmt,(SQLHSTMT raw,SQLUSMALLINT option)) {if(option==SQL_DROP)return SQLFreeHandle(SQL_HANDLE_STMT,raw);return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s)->SQLRETURN {switch(option){case SQL_CLOSE:close_result(s);break;case SQL_UNBIND:s.columns.clear();break;case SQL_RESET_PARAMS:s.params.clear();break;default:bad("HY092","Invalid statement-free option");}return SQL_SUCCESS;});}
FN(SQLCancel,(SQLHSTMT raw)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt&)->SQLRETURN {unsupported();});}
FN(SQLEndTran,(SQLSMALLINT type,SQLHANDLE raw,SQLSMALLINT completion)) {
  if(type==SQL_HANDLE_DBC)return api<Conn>(raw,type,[&](Conn& c){return end_transaction(c,completion);});
  if(type==SQL_HANDLE_ENV)return api<Env>(raw,type,[&](Env& e)->SQLRETURN {if(completion!=SQL_COMMIT&&completion!=SQL_ROLLBACK)bad("HY012","Invalid transaction operation");for(auto& [key,h]:handles){(void)key;if(h->parent==&e)end_transaction(*static_cast<Conn*>(h.get()),completion);}return SQL_SUCCESS;});
  std::lock_guard guard(mutex);if(!find(raw,type))return SQL_INVALID_HANDLE;return SQL_ERROR;
}
FN(SQLTransact,(SQLHENV e,SQLHDBC c,SQLUSMALLINT completion)) {return SQLEndTran(c?SQL_HANDLE_DBC:SQL_HANDLE_ENV,c?c:e,static_cast<SQLSMALLINT>(completion));}
namespace {
SQLRETURN describe_col(Stmt& s,SQLUSMALLINT n,SQLPOINTER name,SQLSMALLINT cap,SQLSMALLINT* len,SQLSMALLINT* sql,SQLULEN* size,SQLSMALLINT* scale,SQLSMALLINT* nullable,bool w) {
  int col=column(s,n);auto t=pg_type(PQftype(s.result,col),PQfmod(s.result,col));if(sql)*sql=t.sql;if(size)*size=t.size;if(scale)*scale=t.scale;if(nullable)*nullable=SQL_NULLABLE_UNKNOWN;
  return out_text(s,PQfname(s.result,col),name,cap,len,w);
}
SQLRETURN col_attr(Stmt& s,SQLUSMALLINT n,SQLUSMALLINT attr,SQLPOINTER text,SQLSMALLINT cap,SQLSMALLINT* len,SQLLEN* numeric,bool w) {
  if(attr==SQL_DESC_COUNT||attr==SQL_COLUMN_COUNT) {ensure_description(s);if(!s.result)bad("HY010","Statement has no result");if(numeric)*numeric=PQnfields(s.result);return SQL_SUCCESS;}
  int col=column(s,n);auto t=pg_type(PQftype(s.result,col),PQfmod(s.result,col));
  switch(attr) {case SQL_DESC_NAME:case SQL_COLUMN_NAME:case SQL_DESC_LABEL:return out_text(s,PQfname(s.result,col),text,cap,len,w,true);case SQL_DESC_TYPE_NAME:return out_text(s,t.name,text,cap,len,w,true);default:break;}
  SQLLEN value=0;
  switch(attr) {case SQL_DESC_TYPE:case SQL_DESC_CONCISE_TYPE:value=t.sql;break;case SQL_DESC_LENGTH:case SQL_COLUMN_LENGTH:case SQL_DESC_DISPLAY_SIZE:value=static_cast<SQLLEN>(t.size);break;case SQL_DESC_PRECISION:case SQL_COLUMN_PRECISION:value=static_cast<SQLLEN>(t.size);break;case SQL_DESC_SCALE:case SQL_COLUMN_SCALE:value=t.scale;break;case SQL_DESC_NULLABLE:case SQL_COLUMN_NULLABLE:value=SQL_NULLABLE_UNKNOWN;break;case SQL_DESC_UNSIGNED:value=0;break;case SQL_DESC_OCTET_LENGTH:value=PQfsize(s.result,col)>0?PQfsize(s.result,col):static_cast<SQLLEN>(t.size);break;default:unsupported();}
  if(numeric)*numeric=value;
  if(len)*len=0;
  return SQL_SUCCESS;
}
}
FN(SQLDescribeCol,(SQLHSTMT raw,SQLUSMALLINT n,SQLCHAR* name,SQLSMALLINT cap,SQLSMALLINT* len,SQLSMALLINT* t,SQLULEN* size,SQLSMALLINT* scale,SQLSMALLINT* nullable)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return describe_col(s,n,name,cap,len,t,size,scale,nullable,false);});}
FN(SQLDescribeColA,(SQLHSTMT s,SQLUSMALLINT n,SQLCHAR* name,SQLSMALLINT cap,SQLSMALLINT* len,SQLSMALLINT* t,SQLULEN* size,SQLSMALLINT* scale,SQLSMALLINT* nullable)) {return SQLDescribeCol(s,n,name,cap,len,t,size,scale,nullable);}
FN(SQLDescribeColW,(SQLHSTMT raw,SQLUSMALLINT n,SQLWCHAR* name,SQLSMALLINT cap,SQLSMALLINT* len,SQLSMALLINT* t,SQLULEN* size,SQLSMALLINT* scale,SQLSMALLINT* nullable)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return describe_col(s,n,name,cap,len,t,size,scale,nullable,true);});}
FN(SQLColAttribute,(SQLHSTMT raw,SQLUSMALLINT n,SQLUSMALLINT a,SQLPOINTER text,SQLSMALLINT cap,SQLSMALLINT* len,SQLLEN* value)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return col_attr(s,n,a,text,cap,len,value,false);});}
FN(SQLColAttributeA,(SQLHSTMT s,SQLUSMALLINT n,SQLUSMALLINT a,SQLPOINTER text,SQLSMALLINT cap,SQLSMALLINT* len,SQLLEN* value)) {return SQLColAttribute(s,n,a,text,cap,len,value);}
FN(SQLColAttributeW,(SQLHSTMT raw,SQLUSMALLINT n,SQLUSMALLINT a,SQLPOINTER text,SQLSMALLINT cap,SQLSMALLINT* len,SQLLEN* value)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return col_attr(s,n,a,text,cap,len,value,true);});}
namespace {
SQLRETURN get_info(Conn& c,SQLUSMALLINT type,SQLPOINTER output,SQLSMALLINT capacity,SQLSMALLINT* length,bool w) {
  std::optional<std::string> text;
  switch(type) {
    case SQL_DRIVER_NAME:text="libdugresodbc.so";break;case SQL_DRIVER_VER:text="00.01.0000";break;case SQL_ODBC_VER:case SQL_DRIVER_ODBC_VER:text="03.80";break;
    case SQL_DBMS_NAME:text="PostgreSQL";break;case SQL_DBMS_VER:{connected(c);int v=PQserverVersion(c.pg);char b[32];std::snprintf(b,sizeof(b),"%02d.%02d.%04d",v/10000,v>=100000?0:(v/100)%100,v>=100000?v%10000:v%100);text=b;break;}
    case SQL_DATA_SOURCE_NAME:text=c.dsn;break;case SQL_SERVER_NAME:connected(c);text=PQhost(c.pg);break;case SQL_DATABASE_NAME:connected(c);text=PQdb(c.pg);break;case SQL_USER_NAME:connected(c);text=PQuser(c.pg);break;
    case SQL_IDENTIFIER_QUOTE_CHAR:text="\"";break;case SQL_SEARCH_PATTERN_ESCAPE:text="\\";break;case SQL_SCHEMA_TERM:text="schema";break;case SQL_CATALOG_TERM:text="database";break;case SQL_CATALOG_NAME_SEPARATOR:text=".";break;
    case SQL_DATA_SOURCE_READ_ONLY:text=c.readonly?"Y":"N";break;case SQL_ACCESSIBLE_TABLES:text="Y";break;case SQL_MULT_RESULT_SETS:case SQL_MULTIPLE_ACTIVE_TXN:case SQL_PROCEDURES:case SQL_ACCESSIBLE_PROCEDURES:text="N";break;
    default:break;
  }
  if(text)return out_text(c,*text,output,capacity,length,w,true);
  SQLUINTEGER value=0;bool small=false;
  switch(type) {
    case SQL_MAX_COLUMN_NAME_LEN:case SQL_MAX_CURSOR_NAME_LEN:case SQL_MAX_SCHEMA_NAME_LEN:case SQL_MAX_CATALOG_NAME_LEN:case SQL_MAX_TABLE_NAME_LEN:value=63;small=true;break;
    case SQL_MAX_CONCURRENT_ACTIVITIES:case SQL_MAX_DRIVER_CONNECTIONS:value=0;small=true;break;
    case SQL_CURSOR_COMMIT_BEHAVIOR:value=SQL_CB_PRESERVE;small=true;break;case SQL_TXN_CAPABLE:value=SQL_TC_ALL;small=true;break;case SQL_IDENTIFIER_CASE:value=SQL_IC_LOWER;small=true;break;case SQL_CATALOG_LOCATION:value=SQL_CL_START;small=true;break;
    case SQL_DEFAULT_TXN_ISOLATION:value=SQL_TXN_READ_COMMITTED;break;case SQL_TXN_ISOLATION_OPTION:value=SQL_TXN_READ_UNCOMMITTED|SQL_TXN_READ_COMMITTED|SQL_TXN_REPEATABLE_READ|SQL_TXN_SERIALIZABLE;break;case SQL_GETDATA_EXTENSIONS:value=SQL_GD_ANY_COLUMN|SQL_GD_ANY_ORDER;break;case SQL_ASYNC_MODE:value=SQL_AM_NONE;break;
    default:unsupported();
  }
  if(!output)bad("HY009","Null information output pointer");
  if(small) {SQLUSMALLINT v=static_cast<SQLUSMALLINT>(value);std::memcpy(output,&v,sizeof(v));if(length)*length=sizeof(v);}
  else {std::memcpy(output,&value,sizeof(value));if(length)*length=sizeof(value);}
  return SQL_SUCCESS;
}
SQLRETURN diag_rec(Handle& h,SQLSMALLINT rec,void* state,SQLINTEGER* native,void* output,SQLSMALLINT cap,SQLSMALLINT* length,bool w) {
  if(rec<1||cap<0)return SQL_ERROR;
  if(static_cast<size_t>(rec)>h.diag.size())return SQL_NO_DATA;
  auto& d=h.diag[static_cast<size_t>(rec-1)];
  if(native)*native=d.native;
  if(state) {if(w) {auto* p=static_cast<SQLWCHAR*>(state);for(size_t i=0;i<5;++i)p[i]=static_cast<unsigned char>(d.state[i]);p[5]=0;}else {std::memcpy(state,d.state.data(),5);static_cast<char*>(state)[5]=0;}}
  return out_text(h,d.message,output,cap,length,w,false,true);
}
SQLRETURN diag_field(Handle& h,SQLSMALLINT rec,SQLSMALLINT field,SQLPOINTER output,SQLSMALLINT cap,SQLSMALLINT* length,bool w) {
  if(cap<0)return SQL_ERROR;
  if(field==SQL_DIAG_NUMBER) {if(output)*static_cast<SQLINTEGER*>(output)=static_cast<SQLINTEGER>(h.diag.size());return SQL_SUCCESS;}
  if(field==SQL_DIAG_RETURNCODE) {if(output)*static_cast<SQLRETURN*>(output)=h.last;return SQL_SUCCESS;}
  if(field==SQL_DIAG_ROW_COUNT) {if(h.type!=SQL_HANDLE_STMT)return SQL_ERROR;if(output)*static_cast<SQLLEN*>(output)=static_cast<Stmt&>(h).affected;return SQL_SUCCESS;}
  if(rec<1)return SQL_ERROR;
  if(static_cast<size_t>(rec)>h.diag.size())return SQL_NO_DATA;
  const auto& d=h.diag[static_cast<size_t>(rec-1)];
  switch(field) {
    case SQL_DIAG_SQLSTATE:return out_text(h,d.state,output,cap,length,w,true,true);
    case SQL_DIAG_MESSAGE_TEXT:return out_text(h,d.message,output,cap,length,w,true,true);
    case SQL_DIAG_NATIVE:if(output)*static_cast<SQLINTEGER*>(output)=d.native;return SQL_SUCCESS;
    case SQL_DIAG_CLASS_ORIGIN:case SQL_DIAG_SUBCLASS_ORIGIN:return out_text(h,d.state.starts_with("HY")||d.state.starts_with("IM")?"ODBC 3.0":"ISO 9075",output,cap,length,w,true,true);
    case SQL_DIAG_ROW_NUMBER:case SQL_DIAG_COLUMN_NUMBER:if(output)*static_cast<SQLLEN*>(output)=-2;return SQL_SUCCESS;
    default:return SQL_ERROR;
  }
}
SQLRETURN metadata_query(Stmt& s,const std::string& sql,const std::vector<std::optional<std::string>>& args) {
  connected(*s.conn());close_result(s);s.prepared=false;s.query.clear();s.param_count=0;
  if(!s.conn()->autocommit&&PQtransactionStatus(s.conn()->pg)==PQTRANS_IDLE)command(*s.conn(),"BEGIN");
  std::vector<const char*> params;for(const auto& a:args)params.push_back(a?a->c_str():nullptr);
  auto* result=PQexecParams(s.conn()->pg,sql.c_str(),static_cast<int>(params.size()),nullptr,params.data(),nullptr,nullptr,0);
  if(!result||PQresultStatus(result)!=PGRES_TUPLES_OK)pg_error(result,s.conn()->pg);
  s.result=result;s.executed=true;return SQL_SUCCESS;
}
SQLRETURN tables(Stmt& s,const std::optional<std::string>& catalog,const std::optional<std::string>& schema,const std::optional<std::string>& table,const std::optional<std::string>& types) {
  if(catalog&&*catalog=="%"&&schema&&schema->empty()&&table&&table->empty())
    return metadata_query(s,"SELECT current_database()::varchar AS \"TABLE_CAT\",NULL::varchar AS \"TABLE_SCHEM\",NULL::varchar AS \"TABLE_NAME\",NULL::varchar AS \"TABLE_TYPE\",NULL::varchar AS \"REMARKS\"",{});
  if(schema&&*schema=="%"&&catalog&&catalog->empty()&&table&&table->empty())
    return metadata_query(s,"SELECT NULL::varchar AS \"TABLE_CAT\",nspname::varchar AS \"TABLE_SCHEM\",NULL::varchar AS \"TABLE_NAME\",NULL::varchar AS \"TABLE_TYPE\",NULL::varchar AS \"REMARKS\" FROM pg_catalog.pg_namespace ORDER BY 2",{});
  if(types&&*types=="%"&&catalog&&catalog->empty()&&schema&&schema->empty()&&table&&table->empty())
    return metadata_query(s,"SELECT NULL::varchar AS \"TABLE_CAT\",NULL::varchar AS \"TABLE_SCHEM\",NULL::varchar AS \"TABLE_NAME\",t::varchar AS \"TABLE_TYPE\",NULL::varchar AS \"REMARKS\" FROM (VALUES ('TABLE'),('VIEW'),('SYSTEM TABLE')) AS v(t) ORDER BY 4",{});
  std::optional<std::string> wanted;
  if(types&&!types->empty()) {std::string value;size_t pos=0;while(pos<types->size()){auto end=types->find(',',pos);if(end==std::string::npos)end=types->size();std::string item=trim(types->substr(pos,end-pos));if(item.size()>=2&&item.front()=='\''&&item.back()=='\'')item=item.substr(1,item.size()-2);if(!value.empty())value+='|';value+=item;pos=end+1;}wanted=value;}
  return metadata_query(s,R"SQL(SELECT current_database()::varchar AS "TABLE_CAT",n.nspname::varchar AS "TABLE_SCHEM",c.relname::varchar AS "TABLE_NAME",(CASE WHEN n.nspname IN ('pg_catalog','information_schema') THEN 'SYSTEM TABLE' WHEN c.relkind IN ('v','m') THEN 'VIEW' ELSE 'TABLE' END)::varchar AS "TABLE_TYPE",pg_catalog.obj_description(c.oid,'pg_class')::varchar AS "REMARKS" FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE c.relkind IN ('r','p','v','m','f') AND ($1::text IS NULL OR current_database() LIKE $1 ESCAPE '\') AND ($2::text IS NULL OR n.nspname LIKE $2 ESCAPE '\') AND ($3::text IS NULL OR c.relname LIKE $3 ESCAPE '\') AND ($4::text IS NULL OR (CASE WHEN n.nspname IN ('pg_catalog','information_schema') THEN 'SYSTEM TABLE' WHEN c.relkind IN ('v','m') THEN 'VIEW' ELSE 'TABLE' END)=ANY(string_to_array($4,'|'))) ORDER BY 4,1,2,3)SQL",{catalog,schema,table,wanted});
}
// SQLColumns has the exact ODBC 3 eighteen-column shape. Unknown PG types are text.
SQLRETURN columns(Stmt& s,const std::optional<std::string>& catalog,const std::optional<std::string>& schema,const std::optional<std::string>& table,const std::optional<std::string>& col) {
  return metadata_query(s,R"SQL(WITH cols AS (SELECT current_database()::varchar AS cat,n.nspname::varchar AS schem,c.relname::varchar AS tbl,a.attname::varchar AS col,a.attnum, a.attnotnull, a.atttypid, a.atttypmod,pg_catalog.format_type(a.atttypid,a.atttypmod)::varchar AS typename,pg_catalog.col_description(c.oid,a.attnum)::varchar AS remarks,pg_catalog.pg_get_expr(d.adbin,d.adrelid)::varchar AS def, CASE a.atttypid WHEN 16 THEN -7 WHEN 20 THEN -5 WHEN 21 THEN 5 WHEN 23 THEN 4 WHEN 26 THEN -5 WHEN 700 THEN 7 WHEN 701 THEN 8 WHEN 1700 THEN 2 WHEN 1082 THEN 91 WHEN 1083 THEN 92 WHEN 1114 THEN 93 WHEN 17 THEN -3 WHEN 1042 THEN 1 WHEN 1043 THEN 12 WHEN 2950 THEN 1 ELSE -1 END::smallint AS dtype FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum WHERE c.relkind IN ('r','p','v','m','f') AND a.attnum>0 AND NOT a.attisdropped AND ($1::text IS NULL OR current_database() LIKE $1 ESCAPE '\') AND ($2::text IS NULL OR n.nspname LIKE $2 ESCAPE '\') AND ($3::text IS NULL OR c.relname LIKE $3 ESCAPE '\') AND ($4::text IS NULL OR a.attname LIKE $4 ESCAPE '\')) SELECT cat AS "TABLE_CAT",schem AS "TABLE_SCHEM",tbl AS "TABLE_NAME",col AS "COLUMN_NAME",dtype AS "DATA_TYPE",typename AS "TYPE_NAME",(CASE atttypid WHEN 16 THEN 1 WHEN 20 THEN 19 WHEN 21 THEN 5 WHEN 23 THEN 10 WHEN 26 THEN 10 WHEN 700 THEN 7 WHEN 701 THEN 15 WHEN 1700 THEN CASE WHEN atttypmod>=4 THEN ((atttypmod-4)>>16)&65535 ELSE 38 END WHEN 1082 THEN 10 WHEN 1083 THEN 15 WHEN 1114 THEN 26 WHEN 2950 THEN 36 ELSE CASE WHEN atttypid IN (1042,1043) AND atttypmod>=4 THEN atttypmod-4 ELSE NULL END END)::integer AS "COLUMN_SIZE",NULL::integer AS "BUFFER_LENGTH",(CASE WHEN atttypid=1700 AND atttypmod>=4 THEN (atttypmod-4)&65535 WHEN atttypid IN (1083,1114) THEN 6 WHEN atttypid IN (20,21,23,26) THEN 0 ELSE NULL END)::smallint AS "DECIMAL_DIGITS",(CASE WHEN atttypid IN (20,21,23,26,1700) THEN 10 WHEN atttypid IN (700,701) THEN 2 ELSE NULL END)::smallint AS "NUM_PREC_RADIX",(CASE WHEN attnotnull THEN 0 ELSE 1 END)::smallint AS "NULLABLE",remarks AS "REMARKS",def AS "COLUMN_DEF",(CASE WHEN dtype IN (91,92,93) THEN 9 ELSE dtype END)::smallint AS "SQL_DATA_TYPE",(CASE dtype WHEN 91 THEN 1 WHEN 92 THEN 2 WHEN 93 THEN 3 ELSE NULL END)::smallint AS "SQL_DATETIME_SUB",(CASE WHEN atttypid IN (1042,1043) AND atttypmod>=4 THEN (atttypmod-4)*4 ELSE NULL END)::integer AS "CHAR_OCTET_LENGTH",attnum::integer AS "ORDINAL_POSITION",(CASE WHEN attnotnull THEN 'NO' ELSE 'YES' END)::varchar AS "IS_NULLABLE" FROM cols ORDER BY 1,2,3,17)SQL",{catalog,schema,table,col});
}
std::optional<std::string> optional_text(SQLCHAR* p,SQLSMALLINT n) {if(!p)return std::nullopt;return narrow(p,n);}
std::optional<std::string> optional_text(SQLWCHAR* p,SQLSMALLINT n) {if(!p)return std::nullopt;return wide(p,n);}
SQLRETURN type_info(Stmt& s,SQLSMALLINT requested) {
  struct T {const char* name;SQLSMALLINT sql;int size;bool quoted;const char* params;SQLSMALLINT scale;};
  static const T types[]={{"bool",SQL_BIT,1,false,nullptr,0},{"int2",SQL_SMALLINT,5,false,nullptr,0},{"int4",SQL_INTEGER,10,false,nullptr,0},{"int8",SQL_BIGINT,19,false,nullptr,0},{"float4",SQL_REAL,7,false,nullptr,0},{"float8",SQL_DOUBLE,15,false,nullptr,0},{"numeric",SQL_NUMERIC,1000,false,"precision,scale",1000},{"numeric",SQL_DECIMAL,1000,false,"precision,scale",1000},{"char",SQL_CHAR,10485760,true,"length",0},{"varchar",SQL_VARCHAR,10485760,true,"length",0},{"text",SQL_LONGVARCHAR,1073741823,true,nullptr,0},{"char",SQL_WCHAR,10485760,true,"length",0},{"varchar",SQL_WVARCHAR,10485760,true,"length",0},{"text",SQL_WLONGVARCHAR,1073741823,true,nullptr,0},{"bytea",SQL_VARBINARY,1073741823,true,nullptr,0},{"bytea",SQL_LONGVARBINARY,1073741823,true,nullptr,0},{"date",SQL_TYPE_DATE,10,true,nullptr,0},{"time",SQL_TYPE_TIME,15,true,"precision",6},{"timestamp",SQL_TYPE_TIMESTAMP,26,true,"precision",6}};
  std::string sql="SELECT * FROM (VALUES ";bool first=true;
  for(auto& t:types) {if(!first)sql+=',';first=false;bool numeric=t.sql==SQL_SMALLINT||t.sql==SQL_INTEGER||t.sql==SQL_BIGINT||t.sql==SQL_NUMERIC||t.sql==SQL_DECIMAL||t.sql==SQL_REAL||t.sql==SQL_DOUBLE;bool datetime=t.sql>=91&&t.sql<=93;
    sql+="('"+std::string(t.name)+"'::varchar,"+std::to_string(t.sql)+"::smallint,"+std::to_string(t.size)+"::integer,"+(t.quoted?"''''::varchar,''''::varchar,":"NULL::varchar,NULL::varchar,");
    sql+=t.params?"'"+std::string(t.params)+"'::varchar":"NULL::varchar";
    sql+=",1::smallint,"+std::string(t.quoted?"1":"0")+"::smallint,3::smallint,"+(numeric?"0::smallint":"NULL::smallint")+",0::smallint,0::smallint,'"+t.name+"'::varchar,0::smallint,"+std::to_string(t.scale)+"::smallint,"+std::to_string(datetime?9:t.sql)+"::smallint,"+(datetime?std::to_string(t.sql-90)+"::smallint":"NULL::smallint")+","+(numeric?std::to_string(t.sql==SQL_REAL||t.sql==SQL_DOUBLE?2:10)+"::integer":"NULL::integer")+",NULL::smallint)";
  }
  sql+=") AS t(\"TYPE_NAME\",\"DATA_TYPE\",\"COLUMN_SIZE\",\"LITERAL_PREFIX\",\"LITERAL_SUFFIX\",\"CREATE_PARAMS\",\"NULLABLE\",\"CASE_SENSITIVE\",\"SEARCHABLE\",\"UNSIGNED_ATTRIBUTE\",\"FIXED_PREC_SCALE\",\"AUTO_UNIQUE_VALUE\",\"LOCAL_TYPE_NAME\",\"MINIMUM_SCALE\",\"MAXIMUM_SCALE\",\"SQL_DATA_TYPE\",\"SQL_DATETIME_SUB\",\"NUM_PREC_RADIX\",\"INTERVAL_PRECISION\") WHERE ($1::smallint=0 OR \"DATA_TYPE\"=$1) ORDER BY \"DATA_TYPE\"";
  return metadata_query(s,sql,{std::to_string(requested)});
}
}
FN(SQLGetInfo,(SQLHDBC raw,SQLUSMALLINT type,SQLPOINTER output,SQLSMALLINT cap,SQLSMALLINT* len)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn& c){return get_info(c,type,output,cap,len,false);});}
FN(SQLGetInfoA,(SQLHDBC c,SQLUSMALLINT t,SQLPOINTER o,SQLSMALLINT n,SQLSMALLINT* l)) {return SQLGetInfo(c,t,o,n,l);}
FN(SQLGetInfoW,(SQLHDBC raw,SQLUSMALLINT type,SQLPOINTER output,SQLSMALLINT cap,SQLSMALLINT* len)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn& c){return get_info(c,type,output,cap,len,true);});}
FN(SQLGetFunctions,(SQLHDBC raw,SQLUSMALLINT function,SQLUSMALLINT* supported)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn&)->SQLRETURN {
  if(!supported)bad("HY009","Null function information pointer");
  static const std::set<unsigned> funcs={1,2,3,4,7,8,9,11,12,13,14,15,16,18,19,20,23,10,40,41,43,44,45,47,54,61,62,63,65,72,6,1001,1003,1005,1006,1007,1010,1011,1012,1014,1016,1019,1020,1021};
  if(function==SQL_API_ALL_FUNCTIONS){std::fill_n(supported,100,0);for(auto f:funcs)if(f<100)supported[f]=1;}
  else if(function==SQL_API_ODBC3_ALL_FUNCTIONS){std::fill_n(supported,SQL_API_ODBC3_ALL_FUNCTIONS_SIZE,0);for(auto f:funcs)supported[f>>4]|=static_cast<SQLUSMALLINT>(1u<<(f&15));}
  else *supported=funcs.contains(function)?1:0;
  return SQL_SUCCESS;
});}
FN(SQLGetDiagRec,(SQLSMALLINT t,SQLHANDLE raw,SQLSMALLINT r,SQLCHAR* state,SQLINTEGER* native,SQLCHAR* output,SQLSMALLINT cap,SQLSMALLINT* len)) {return api<Handle>(raw,t,[&](Handle& h){return diag_rec(h,r,state,native,output,cap,len,false);},false);}
FN(SQLGetDiagRecA,(SQLSMALLINT t,SQLHANDLE raw,SQLSMALLINT r,SQLCHAR* state,SQLINTEGER* native,SQLCHAR* output,SQLSMALLINT cap,SQLSMALLINT* len)) {return SQLGetDiagRec(t,raw,r,state,native,output,cap,len);}
FN(SQLGetDiagRecW,(SQLSMALLINT t,SQLHANDLE raw,SQLSMALLINT r,SQLWCHAR* state,SQLINTEGER* native,SQLWCHAR* output,SQLSMALLINT cap,SQLSMALLINT* len)) {return api<Handle>(raw,t,[&](Handle& h){return diag_rec(h,r,state,native,output,cap,len,true);},false);}
FN(SQLGetDiagField,(SQLSMALLINT t,SQLHANDLE raw,SQLSMALLINT r,SQLSMALLINT f,SQLPOINTER o,SQLSMALLINT cap,SQLSMALLINT* len)) {return api<Handle>(raw,t,[&](Handle& h){return diag_field(h,r,f,o,cap,len,false);},false);}
FN(SQLGetDiagFieldA,(SQLSMALLINT t,SQLHANDLE raw,SQLSMALLINT r,SQLSMALLINT f,SQLPOINTER o,SQLSMALLINT cap,SQLSMALLINT* len)) {return SQLGetDiagField(t,raw,r,f,o,cap,len);}
FN(SQLGetDiagFieldW,(SQLSMALLINT t,SQLHANDLE raw,SQLSMALLINT r,SQLSMALLINT f,SQLPOINTER o,SQLSMALLINT cap,SQLSMALLINT* len)) {return api<Handle>(raw,t,[&](Handle& h){return diag_field(h,r,f,o,cap,len,true);},false);}
FN(SQLGetTypeInfo,(SQLHSTMT raw,SQLSMALLINT type)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return type_info(s,type);});}
FN(SQLGetTypeInfoA,(SQLHSTMT raw,SQLSMALLINT type)) {return SQLGetTypeInfo(raw,type);}
FN(SQLGetTypeInfoW,(SQLHSTMT raw,SQLSMALLINT type)) {return SQLGetTypeInfo(raw,type);}
FN(SQLNativeSql,(SQLHDBC raw,SQLCHAR* input,SQLINTEGER n,SQLCHAR* output,SQLINTEGER cap,SQLINTEGER* len)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn& c){auto parsed=markers(narrow(input,n));return out_text(c,parsed.first,output,cap,len);});}
FN(SQLNativeSqlA,(SQLHDBC c,SQLCHAR* i,SQLINTEGER n,SQLCHAR* o,SQLINTEGER cap,SQLINTEGER* l)) {return SQLNativeSql(c,i,n,o,cap,l);}
FN(SQLNativeSqlW,(SQLHDBC raw,SQLWCHAR* input,SQLINTEGER n,SQLWCHAR* output,SQLINTEGER cap,SQLINTEGER* len)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn& c){auto parsed=markers(wide(input,n));return out_text(c,parsed.first,output,cap,len,true);});}
#define META_FN(name,impl,chartype,suffix) \
FN(name##suffix,(SQLHSTMT raw,chartype* cat,SQLSMALLINT cn,chartype* schema,SQLSMALLINT sn,chartype* table,SQLSMALLINT tn,chartype* extra,SQLSMALLINT en)) { \
  return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return impl(s,optional_text(cat,cn),optional_text(schema,sn),optional_text(table,tn),optional_text(extra,en));}); }
META_FN(SQLTables,tables,SQLCHAR,)
META_FN(SQLTables,tables,SQLCHAR,A)
META_FN(SQLTables,tables,SQLWCHAR,W)
META_FN(SQLColumns,columns,SQLCHAR,)
META_FN(SQLColumns,columns,SQLCHAR,A)
META_FN(SQLColumns,columns,SQLWCHAR,W)
#undef META_FN
#undef FN
namespace {
SQLRETURN primary_keys(Stmt& s,const std::optional<std::string>& cat,const std::optional<std::string>& schema,const std::optional<std::string>& table) {
  if(!table)bad("HY009","Primary-key table name is required");
  return metadata_query(s,R"SQL(SELECT current_database()::varchar AS "TABLE_CAT",n.nspname::varchar AS "TABLE_SCHEM",c.relname::varchar AS "TABLE_NAME",a.attname::varchar AS "COLUMN_NAME",k.pos::smallint AS "KEY_SEQ",p.conname::varchar AS "PK_NAME" FROM pg_catalog.pg_constraint p JOIN pg_catalog.pg_class c ON c.oid=p.conrelid JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace CROSS JOIN LATERAL unnest(p.conkey) WITH ORDINALITY AS k(attnum,pos) JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.attnum WHERE p.contype='p' AND ($1::text IS NULL OR current_database()=$1) AND ($2::text IS NULL OR n.nspname=$2) AND c.relname=$3 ORDER BY 1,2,3,5)SQL",{cat,schema,table});
}
SQLRETURN legacy_error(SQLHENV e,SQLHDBC c,SQLHSTMT s,void* state,SQLINTEGER* native,void* output,SQLSMALLINT cap,SQLSMALLINT* len,bool w) {
  SQLSMALLINT type=s?SQL_HANDLE_STMT:c?SQL_HANDLE_DBC:SQL_HANDLE_ENV;SQLHANDLE raw=s?s:c?c:e;
  return api<Handle>(raw,type,[&](Handle& h)->SQLRETURN {auto rc=diag_rec(h,static_cast<SQLSMALLINT>(h.diag_cursor+1),state,native,output,cap,len,w);if(SQL_SUCCEEDED(rc))++h.diag_cursor;return rc;},false);
}
}
#define FN(name,args) extern "C" DUGRES_ODBC_API SQLRETURN SQL_API name args
#define PRIMARY_FN(suffix,character) \
FN(SQLPrimaryKeys##suffix,(SQLHSTMT raw,character* cat,SQLSMALLINT cn,character* schema,SQLSMALLINT sn,character* table,SQLSMALLINT tn)) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt& s){return primary_keys(s,optional_text(cat,cn),optional_text(schema,sn),optional_text(table,tn));});}
PRIMARY_FN(,SQLCHAR)
PRIMARY_FN(A,SQLCHAR)
PRIMARY_FN(W,SQLWCHAR)
#undef PRIMARY_FN
#define UNSUPPORTED_STMT(name,args) FN(name,args) {return api<Stmt>(raw,SQL_HANDLE_STMT,[&](Stmt&)->SQLRETURN{unsupported();});}
UNSUPPORTED_STMT(SQLParamData,(SQLHSTMT raw,SQLPOINTER*))
UNSUPPORTED_STMT(SQLPutData,(SQLHSTMT raw,SQLPOINTER,SQLLEN))
UNSUPPORTED_STMT(SQLSetPos,(SQLHSTMT raw,SQLUSMALLINT,SQLUSMALLINT,SQLUSMALLINT))
UNSUPPORTED_STMT(SQLBulkOperations,(SQLHSTMT raw,SQLSMALLINT))
#define OPTIONAL_TEXT_STMT(suffix,character) \
UNSUPPORTED_STMT(SQLGetCursorName##suffix,(SQLHSTMT raw,character*,SQLSMALLINT,SQLSMALLINT*)) \
UNSUPPORTED_STMT(SQLSetCursorName##suffix,(SQLHSTMT raw,character*,SQLSMALLINT)) \
UNSUPPORTED_STMT(SQLProcedures##suffix,(SQLHSTMT raw,character*,SQLSMALLINT,character*,SQLSMALLINT,character*,SQLSMALLINT)) \
UNSUPPORTED_STMT(SQLTablePrivileges##suffix,(SQLHSTMT raw,character*,SQLSMALLINT,character*,SQLSMALLINT,character*,SQLSMALLINT))
OPTIONAL_TEXT_STMT(,SQLCHAR)
OPTIONAL_TEXT_STMT(A,SQLCHAR)
OPTIONAL_TEXT_STMT(W,SQLWCHAR)
#undef OPTIONAL_TEXT_STMT
#undef UNSUPPORTED_STMT
#define BROWSE_FN(suffix,character) \
FN(SQLBrowseConnect##suffix,(SQLHDBC raw,character*,SQLSMALLINT,character*,SQLSMALLINT,SQLSMALLINT*)) {return api<Conn>(raw,SQL_HANDLE_DBC,[&](Conn&)->SQLRETURN{unsupported();});}
BROWSE_FN(,SQLCHAR)
BROWSE_FN(A,SQLCHAR)
BROWSE_FN(W,SQLWCHAR)
#undef BROWSE_FN
FN(SQLError,(SQLHENV e,SQLHDBC c,SQLHSTMT s,SQLCHAR* state,SQLINTEGER* native,SQLCHAR* output,SQLSMALLINT cap,SQLSMALLINT* len)) {return legacy_error(e,c,s,state,native,output,cap,len,false);}
FN(SQLErrorA,(SQLHENV e,SQLHDBC c,SQLHSTMT s,SQLCHAR* state,SQLINTEGER* native,SQLCHAR* output,SQLSMALLINT cap,SQLSMALLINT* len)) {return legacy_error(e,c,s,state,native,output,cap,len,false);}
FN(SQLErrorW,(SQLHENV e,SQLHDBC c,SQLHSTMT s,SQLWCHAR* state,SQLINTEGER* native,SQLWCHAR* output,SQLSMALLINT cap,SQLSMALLINT* len)) {return legacy_error(e,c,s,state,native,output,cap,len,true);}
#undef FN
