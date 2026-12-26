// SPDX-License-Identifier: MIT
#include "dugres/odbc.h"
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <string>
#include <vector>
#include <fstream>
#include <filesystem>
#include <stdexcept>

namespace {
void check(bool ok,const char* message) {if(!ok)throw std::runtime_error(message);}
SQLCHAR* a(const char* s) {return reinterpret_cast<SQLCHAR*>(const_cast<char*>(s));}
SQLWCHAR* w(const char16_t* s) {return reinterpret_cast<SQLWCHAR*>(const_cast<char16_t*>(s));}
std::string diagnostic(SQLSMALLINT type,SQLHANDLE h) {SQLCHAR state[6]{},message[2048]{};SQLGetDiagRec(type,h,1,state,nullptr,message,sizeof(message),nullptr);return std::string(reinterpret_cast<char*>(state))+": "+reinterpret_cast<char*>(message);}
void ok(SQLRETURN rc,SQLSMALLINT type,SQLHANDLE h) {if(!SQL_SUCCEEDED(rc))throw std::runtime_error(diagnostic(type,h));}
void state(SQLSMALLINT type,SQLHANDLE h,const char* expected) {SQLCHAR s[6]{};check(SQLGetDiagRec(type,h,1,s,nullptr,nullptr,0,nullptr)==SQL_SUCCESS,"Read SQLSTATE");check(std::strcmp(reinterpret_cast<char*>(s),expected)==0,"Unexpected SQLSTATE");}
void exec(SQLHSTMT s,const char* sql) {ok(SQLExecDirect(s,a(sql),SQL_NTS),SQL_HANDLE_STMT,s);}
std::string text(SQLHSTMT s,SQLUSMALLINT n) {char value[4096]{};SQLLEN length=0;ok(SQLGetData(s,n,SQL_C_CHAR,value,sizeof(value),&length),SQL_HANDLE_STMT,s);if(length==SQL_NULL_DATA)return "<NULL>";return value;}
SQLINTEGER integer(SQLHSTMT s,SQLUSMALLINT n=1) {SQLINTEGER value=0;SQLLEN length=0;ok(SQLGetData(s,n,SQL_C_SLONG,&value,0,&length),SQL_HANDLE_STMT,s);check(length==4,"32-bit SQLINTEGER data");return value;}
struct Handles {SQLHENV e=nullptr;SQLHDBC c=nullptr;SQLHSTMT s=nullptr;~Handles(){if(s)SQLFreeHandle(SQL_HANDLE_STMT,s);if(c){SQLDisconnect(c);SQLFreeHandle(SQL_HANDLE_DBC,c);}if(e)SQLFreeHandle(SQL_HANDLE_ENV,e);}};
void offline(Handles& h) {
  check(sizeof(SQLLEN)==8&&sizeof(SQLULEN)==8&&sizeof(SQLWCHAR)==2,"ODBC widths");
  check(SQLFreeHandle(SQL_HANDLE_STMT,reinterpret_cast<SQLHANDLE>(0x1234))==SQL_INVALID_HANDLE,"Invalid handle detection");
  ok(SQLAllocHandle(SQL_HANDLE_ENV,nullptr,&h.e),SQL_HANDLE_ENV,h.e);
  check(SQLAllocHandle(SQL_HANDLE_DBC,h.e,&h.c)==SQL_ERROR,"Version required");state(SQL_HANDLE_ENV,h.e,"HY010");
  ok(SQLSetEnvAttr(h.e,SQL_ATTR_ODBC_VERSION,reinterpret_cast<void*>(SQL_OV_ODBC3_80),0),SQL_HANDLE_ENV,h.e);
  ok(SQLAllocHandle(SQL_HANDLE_DBC,h.e,&h.c),SQL_HANDLE_ENV,h.e);
  check(SQLFreeHandle(SQL_HANDLE_ENV,h.e)==SQL_ERROR,"Live child detected");state(SQL_HANDLE_ENV,h.e,"HY010");
  SQLUINTEGER mode=0;ok(SQLGetConnectAttr(h.c,SQL_ATTR_AUTOCOMMIT,&mode,0,nullptr),SQL_HANDLE_DBC,h.c);check(mode==SQL_AUTOCOMMIT_ON,"Autocommit default");
  check(SQLSetConnectAttr(h.c,SQL_ATTR_ASYNC_ENABLE,reinterpret_cast<void*>(1),0)==SQL_ERROR,"Async unsupported");state(SQL_HANDLE_DBC,h.c,"HYC00");
  SQLWCHAR statew[6]{},messagew[8]{};SQLSMALLINT length=0;
  check(SQLGetDiagRecW(SQL_HANDLE_DBC,h.c,1,statew,nullptr,messagew,8,&length)==SQL_SUCCESS_WITH_INFO,"Wide diagnostic truncation");
  check(statew[0]=='H'&&statew[5]==0&&messagew[7]==0&&length>7,"UTF-16 diagnostic lengths");
  check(SQLGetDiagRec(SQL_HANDLE_DBC,h.c,2,nullptr,nullptr,nullptr,0,nullptr)==SQL_NO_DATA,"Diagnostic record bounds");
  SQLINTEGER diagcount=0;check(SQLGetDiagField(SQL_HANDLE_DBC,h.c,0,SQL_DIAG_NUMBER,&diagcount,0,nullptr)==SQL_SUCCESS&&diagcount==1,"Diagnostics are not cleared by reads");
  SQLCHAR output[1024]{};SQLINTEGER outlen=0;
  char embedded[]={'s','e','l','e','c','t',' ','\'',0,'\''};
  check(SQLNativeSql(h.c,reinterpret_cast<SQLCHAR*>(embedded),sizeof(embedded),output,sizeof(output),nullptr)==SQL_ERROR,"Embedded null SQL rejected");state(SQL_HANDLE_DBC,h.c,"42000");
  const char* lexical="SELECT ?, '?', E'\\\'? not a marker', \"?\", $$?$$, $tag$?$tag$ /* ? /* ? */ ? */ -- ?\n, ?";
  ok(SQLNativeSql(h.c,a(lexical),SQL_NTS,output,sizeof(output),&outlen),SQL_HANDLE_DBC,h.c);
  const std::string expected="SELECT $1, '?', E'\\\'? not a marker', \"?\", $$?$$, $tag$?$tag$ /* ? /* ? */ ? */ -- ?\n, $2";
  check(reinterpret_cast<char*>(output)==expected,"Parameter lexical states");
  check(SQLNativeSql(h.c,a("select 'unterminated"),SQL_NTS,output,sizeof(output),nullptr)==SQL_ERROR,"Unterminated literal detected");state(SQL_HANDLE_DBC,h.c,"42000");
  check(SQLNativeSql(h.c,a("select $1, ?"),SQL_NTS,output,sizeof(output),nullptr)==SQL_ERROR,"Native parameters cannot collide");state(SQL_HANDLE_DBC,h.c,"HYC00");
  SQLWCHAR wide_output[40]{};
  ok(SQLNativeSqlW(h.c,w(u"SELECT '😀?', ?"),SQL_NTS,wide_output,40,&outlen),SQL_HANDLE_DBC,h.c);
  check(std::u16string(reinterpret_cast<char16_t*>(wide_output))==u"SELECT '😀?', $1","UTF-16 SQL and marker conversion");
  SQLWCHAR invalid[]={0xd800,0};check(SQLNativeSqlW(h.c,invalid,SQL_NTS,wide_output,40,nullptr)==SQL_ERROR,"Invalid UTF-16 rejected");state(SQL_HANDLE_DBC,h.c,"22018");
  SQLUSMALLINT supported=1;ok(SQLGetFunctions(h.c,58,&supported),SQL_HANDLE_DBC,h.c);check(supported==0,"Unsupported functions not advertised");
  ok(SQLGetFunctions(h.c,72,&supported),SQL_HANDLE_DBC,h.c);check(supported==1,"Binding advertised");
  SQLUSMALLINT bitmap[SQL_API_ODBC3_ALL_FUNCTIONS_SIZE]{};ok(SQLGetFunctions(h.c,SQL_API_ODBC3_ALL_FUNCTIONS,bitmap),SQL_HANDLE_DBC,h.c);check((bitmap[1001>>4]&(1u<<(1001&15)))!=0,"ODBC3 function bitmap");
}
void online(Handles& h,const char* connection) {
  SQLCHAR completed[2048]{};SQLSMALLINT completed_length=0;
  ok(SQLDriverConnect(h.c,nullptr,a(connection),SQL_NTS,completed,sizeof(completed),&completed_length,SQL_DRIVER_NOPROMPT),SQL_HANDLE_DBC,h.c);
  check(std::string(reinterpret_cast<char*>(completed)).find("PWD=")==std::string::npos,"Completed connection redacts password");
  ok(SQLAllocHandle(SQL_HANDLE_STMT,h.c,&h.s),SQL_HANDLE_DBC,h.c);
  check(SQLSetStmtAttr(h.s,SQL_ATTR_ROW_ARRAY_SIZE,reinterpret_cast<void*>(2),0)==SQL_ERROR,"Row arrays unsupported");state(SQL_HANDLE_STMT,h.s,"HYC00");
  check(SQLDescribeParam(h.s,1,nullptr,nullptr,nullptr,nullptr)==SQL_ERROR,"DescribeParam unsupported honestly");state(SQL_HANDLE_STMT,h.s,"HYC00");
  SQLINTEGER value=42;SQLLEN indicator=sizeof(value);
  ok(SQLPrepare(h.s,a("SELECT ?::int AS answer, '?'::text AS literal, $$?$$::text AS dollar /* ? */ -- ?\n"),SQL_NTS),SQL_HANDLE_STMT,h.s);
  SQLSMALLINT count=0;ok(SQLNumResultCols(h.s,&count),SQL_HANDLE_STMT,h.s);check(count==3,"Metadata before execution");ok(SQLNumParams(h.s,&count),SQL_HANDLE_STMT,h.s);check(count==1,"Prepared parameter count");
  check(SQLExecute(h.s)==SQL_ERROR,"Missing binding rejected");state(SQL_HANDLE_STMT,h.s,"07002");
  ok(SQLBindParameter(h.s,1,SQL_PARAM_INPUT,SQL_C_SLONG,SQL_INTEGER,0,0,&value,0,&indicator),SQL_HANDLE_STMT,h.s);
  ok(SQLExecute(h.s),SQL_HANDLE_STMT,h.s);ok(SQLNumResultCols(h.s,&count),SQL_HANDLE_STMT,h.s);check(count==3,"Result columns");
  SQLCHAR name[16]{};SQLSMALLINT datatype=0;SQLULEN column_size=0;
  ok(SQLDescribeCol(h.s,1,name,sizeof(name),nullptr,&datatype,&column_size,nullptr,nullptr),SQL_HANDLE_STMT,h.s);check(datatype==SQL_INTEGER&&column_size==10&&std::strcmp(reinterpret_cast<char*>(name),"answer")==0,"Column metadata");
  ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(integer(h.s)==42&&text(h.s,2)=="?"&&text(h.s,3)=="?","Safe parameters preserve SQL literals");check(SQLFetch(h.s)==SQL_NO_DATA,"Cursor exhaustion");
  // Values containing SQL are data, including embedded punctuation and quotes.
  const char* injection="x'); DROP TABLE dugres_odbc_probe; -- ?";indicator=SQL_NTS;
  ok(SQLPrepare(h.s,a("SELECT ?::text"),SQL_NTS),SQL_HANDLE_STMT,h.s);ok(SQLBindParameter(h.s,1,SQL_PARAM_INPUT,SQL_C_CHAR,SQL_VARCHAR,0,0,a(injection),0,&indicator),SQL_HANDLE_STMT,h.s);ok(SQLExecute(h.s),SQL_HANDLE_STMT,h.s);ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(text(h.s,1)==injection,"Parameter injection is inert");
  ok(SQLFreeStmt(h.s,SQL_RESET_PARAMS),SQL_HANDLE_STMT,h.s);
  exec(h.s,"SELECT 'abcdef'::text, NULL::text, '😀é'::text, decode('0001ff','hex'), 9223372036854775807::bigint, true, '2026-12-04 12:34:56.123456'::timestamp");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);
  char chunk[4]{};SQLLEN length=0;
  check(SQLGetData(h.s,1,SQL_C_CHAR,chunk,sizeof(chunk),&length)==SQL_SUCCESS_WITH_INFO&&std::string(chunk)=="abc"&&length==6,"First GetData chunk");state(SQL_HANDLE_STMT,h.s,"01004");
  ok(SQLGetData(h.s,1,SQL_C_CHAR,chunk,sizeof(chunk),&length),SQL_HANDLE_STMT,h.s);check(std::string(chunk)=="def"&&length==3,"Second GetData chunk");check(SQLGetData(h.s,1,SQL_C_CHAR,chunk,sizeof(chunk),&length)==SQL_NO_DATA,"GetData exhaustion");
  ok(SQLGetData(h.s,2,SQL_C_CHAR,chunk,sizeof(chunk),&length),SQL_HANDLE_STMT,h.s);check(length==SQL_NULL_DATA,"NULL indicator");
  SQLWCHAR unicode[8]{};ok(SQLGetData(h.s,3,SQL_C_WCHAR,unicode,sizeof(unicode),&length),SQL_HANDLE_STMT,h.s);check(length==6&&std::u16string(reinterpret_cast<char16_t*>(unicode))==u"😀é","Wide GetData uses UTF-16 bytes");
  unsigned char binary[3]{};ok(SQLGetData(h.s,4,SQL_C_BINARY,binary,sizeof(binary),&length),SQL_HANDLE_STMT,h.s);check(length==3&&binary[0]==0&&binary[1]==1&&binary[2]==255,"Binary GetData");
  SQLBIGINT bigint=0;ok(SQLGetData(h.s,5,SQL_C_SBIGINT,&bigint,0,&length),SQL_HANDLE_STMT,h.s);check(bigint==9223372036854775807LL&&length==8,"64-bit values");
  unsigned char bit=0;ok(SQLGetData(h.s,6,SQL_C_BIT,&bit,0,&length),SQL_HANDLE_STMT,h.s);check(bit==1,"Boolean conversion");
  SQL_TIMESTAMP_STRUCT ts{};ok(SQLGetData(h.s,7,SQL_C_TYPE_TIMESTAMP,&ts,0,&length),SQL_HANDLE_STMT,h.s);check(ts.year==2026&&ts.month==12&&ts.day==4&&ts.fraction==123456000,"Timestamp conversion");
  SQLWCHAR parameter[]={0xd83d,0xde00,'x',0};indicator=SQL_NTS;
  ok(SQLPrepareW(h.s,w(u"SELECT ?::text AS \"名\""),SQL_NTS),SQL_HANDLE_STMT,h.s);ok(SQLBindParameter(h.s,1,SQL_PARAM_INPUT,SQL_C_WCHAR,SQL_WVARCHAR,0,0,parameter,0,&indicator),SQL_HANDLE_STMT,h.s);ok(SQLExecute(h.s),SQL_HANDLE_STMT,h.s);SQLWCHAR wide_name[8]{};ok(SQLDescribeColW(h.s,1,wide_name,8,nullptr,nullptr,nullptr,nullptr,nullptr),SQL_HANDLE_STMT,h.s);check(wide_name[0]==u'名',"Wide column metadata");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(text(h.s,1)=="😀x","Wide parameter roundtrip");
  ok(SQLFreeStmt(h.s,SQL_RESET_PARAMS),SQL_HANDLE_STMT,h.s);
  SQLINTEGER bound=0;SQLLEN boundlen=0;SQLULEN fetched=0;
  ok(SQLBindCol(h.s,1,SQL_C_SLONG,&bound,0,&boundlen),SQL_HANDLE_STMT,h.s);ok(SQLSetStmtAttr(h.s,SQL_ATTR_ROWS_FETCHED_PTR,&fetched,0),SQL_HANDLE_STMT,h.s);exec(h.s,"SELECT 7 UNION ALL SELECT 8");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(bound==7&&boundlen==4&&fetched==1,"Bound column fetch");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(bound==8,"Next bound row");check(SQLFetch(h.s)==SQL_NO_DATA&&fetched==0,"Rows fetched at end");ok(SQLFreeStmt(h.s,SQL_UNBIND),SQL_HANDLE_STMT,h.s);
  exec(h.s,"CREATE TEMP TABLE dugres_odbc_probe(id integer PRIMARY KEY, value varchar(80))");
  ok(SQLSetConnectAttr(h.c,SQL_ATTR_AUTOCOMMIT,reinterpret_cast<void*>(SQL_AUTOCOMMIT_OFF),0),SQL_HANDLE_DBC,h.c);
  exec(h.s,"INSERT INTO dugres_odbc_probe VALUES (1,'rolled back')");SQLLEN affected=0;ok(SQLRowCount(h.s,&affected),SQL_HANDLE_STMT,h.s);check(affected==1,"Affected row count");ok(SQLEndTran(SQL_HANDLE_DBC,h.c,SQL_ROLLBACK),SQL_HANDLE_DBC,h.c);exec(h.s,"SELECT count(*)::int FROM dugres_odbc_probe");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(integer(h.s)==0,"Rollback");ok(SQLEndTran(SQL_HANDLE_ENV,h.e,SQL_COMMIT),SQL_HANDLE_ENV,h.e);
  exec(h.s,"INSERT INTO dugres_odbc_probe VALUES (2,'committed')");ok(SQLTransact(nullptr,h.c,SQL_COMMIT),SQL_HANDLE_DBC,h.c);ok(SQLSetConnectAttr(h.c,SQL_ATTR_AUTOCOMMIT,reinterpret_cast<void*>(SQL_AUTOCOMMIT_ON),0),SQL_HANDLE_DBC,h.c);
  ok(SQLPrimaryKeys(h.s,nullptr,0,nullptr,0,a("dugres_odbc_probe"),SQL_NTS),SQL_HANDLE_STMT,h.s);ok(SQLNumResultCols(h.s,&count),SQL_HANDLE_STMT,h.s);check(count==6,"SQLPrimaryKeys shape");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(text(h.s,4)=="id"&&integer(h.s,5)==1,"Primary-key metadata");
  ok(SQLSetConnectAttr(h.c,SQL_ATTR_TXN_ISOLATION,reinterpret_cast<void*>(SQL_TXN_SERIALIZABLE),0),SQL_HANDLE_DBC,h.c);exec(h.s,"SHOW default_transaction_isolation");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(text(h.s,1)=="serializable","Isolation setting");ok(SQLSetConnectAttr(h.c,SQL_ATTR_TXN_ISOLATION,reinterpret_cast<void*>(SQL_TXN_READ_COMMITTED),0),SQL_HANDLE_DBC,h.c);
  ok(SQLTables(h.s,nullptr,0,nullptr,0,a("dugres_odbc_probe"),SQL_NTS,a("'TABLE'"),SQL_NTS),SQL_HANDLE_STMT,h.s);ok(SQLNumResultCols(h.s,&count),SQL_HANDLE_STMT,h.s);check(count==5,"SQLTables shape");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(text(h.s,3)=="dugres_odbc_probe"&&text(h.s,4)=="TABLE","SQLTables actual catalog");
  ok(SQLColumnsW(h.s,nullptr,0,nullptr,0,w(u"dugres_odbc_probe"),SQL_NTS,nullptr,0),SQL_HANDLE_STMT,h.s);ok(SQLNumResultCols(h.s,&count),SQL_HANDLE_STMT,h.s);check(count==18,"SQLColumns shape");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(text(h.s,4)=="id"&&integer(h.s,5)==SQL_INTEGER,"SQLColumns actual type");
  ok(SQLGetTypeInfo(h.s,SQL_INTEGER),SQL_HANDLE_STMT,h.s);ok(SQLNumResultCols(h.s,&count),SQL_HANDLE_STMT,h.s);check(count==19,"SQLGetTypeInfo shape");ok(SQLFetch(h.s),SQL_HANDLE_STMT,h.s);check(text(h.s,1)=="int4"&&integer(h.s,2)==SQL_INTEGER,"Type information");check(SQLFetch(h.s)==SQL_NO_DATA,"Type filtering");
  check(SQLExecDirect(h.s,a("SELECT 1/0"),SQL_NTS)==SQL_ERROR,"Server error propagated");state(SQL_HANDLE_STMT,h.s,"22012");
  check(SQLExecDirect(h.s,a("SELECT * FROM dugres_odbc_missing_table"),SQL_NTS)==SQL_ERROR,"Missing table error");state(SQL_HANDLE_STMT,h.s,"42P01");
  check(SQLGetInfo(h.c,65535,nullptr,0,nullptr)==SQL_ERROR,"Unsupported info fails");state(SQL_HANDLE_DBC,h.c,"HYC00");
  SQLCHAR dbms[32]{};ok(SQLGetInfo(h.c,SQL_DBMS_NAME,dbms,sizeof(dbms),nullptr),SQL_HANDLE_DBC,h.c);check(std::string(reinterpret_cast<char*>(dbms))=="PostgreSQL","DBMS metadata");
  ok(SQLMoreResults(h.s)==SQL_NO_DATA?SQL_SUCCESS:SQL_ERROR,SQL_HANDLE_STMT,h.s);
  ok(SQLFreeHandle(SQL_HANDLE_STMT,h.s),SQL_HANDLE_STMT,h.s);h.s=nullptr;
  ok(SQLDisconnect(h.c),SQL_HANDLE_DBC,h.c);
  // Exercise SQLConnect with an actual odbc.ini DSN and UTF-16 DriverConnect.
  const char* ini=std::getenv("DUGRES_ODBC_TEST_DSN_INI");
  if(ini) {setenv("ODBCINI",ini,1);ok(SQLConnect(h.c,a("DugresTest"),SQL_NTS,nullptr,0,nullptr,0),SQL_HANDLE_DBC,h.c);ok(SQLDisconnect(h.c),SQL_HANDLE_DBC,h.c);}
  std::u16string conn;for(unsigned char ch:std::string(connection)){check(ch<128,"ASCII test connection");conn.push_back(ch);}ok(SQLDriverConnectW(h.c,nullptr,w(conn.c_str()),SQL_NTS,nullptr,0,nullptr,SQL_DRIVER_NOPROMPT),SQL_HANDLE_DBC,h.c);ok(SQLDisconnect(h.c),SQL_HANDLE_DBC,h.c);
}
}
int main() {try{Handles h;offline(h);const char* connection=std::getenv("DUGRES_ODBC_TEST_CONNSTR");if(connection&&*connection){online(h,connection);std::cout<<"ODBC offline and PostgreSQL integration tests passed\n";}else std::cout<<"ODBC offline tests passed; integration skipped (set DUGRES_ODBC_TEST_CONNSTR)\n";return 0;}catch(const std::exception& e){std::cerr<<"ODBC test failed: "<<e.what()<<'\n';return 1;}}
