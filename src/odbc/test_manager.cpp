// SPDX-License-Identifier: MIT
// Optional integration smoke against an external manager; never a runtime dependency.
#include "dugres/odbc.h"
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <string>

int main() {
  const char* connection=std::getenv("DUGRES_ODBC_MANAGER_CONNSTR");
  if(!connection || !*connection) {std::cout<<"ODBC manager integration skipped (set DUGRES_ODBC_MANAGER_CONNSTR)\n";return 77;}
  SQLHENV env=nullptr; SQLHDBC conn=nullptr; SQLHSTMT stmt=nullptr;
  auto check=[&](SQLRETURN rc,SQLSMALLINT type,SQLHANDLE h) {
    if(SQL_SUCCEEDED(rc))return true;
    SQLCHAR state[6]{},message[1024]{};
    SQLGetDiagRec(type,h,1,state,nullptr,message,sizeof(message),nullptr);
    std::cerr<<"Manager test: "<<state<<": "<<message<<'\n';return false;
  };
  bool success=check(SQLAllocHandle(SQL_HANDLE_ENV,nullptr,&env),SQL_HANDLE_ENV,env)
    &&check(SQLSetEnvAttr(env,SQL_ATTR_ODBC_VERSION,reinterpret_cast<void*>(SQL_OV_ODBC3),0),SQL_HANDLE_ENV,env)
    &&check(SQLAllocHandle(SQL_HANDLE_DBC,env,&conn),SQL_HANDLE_ENV,env)
    &&check(SQLDriverConnect(conn,nullptr,reinterpret_cast<SQLCHAR*>(const_cast<char*>(connection)),SQL_NTS,nullptr,0,nullptr,SQL_DRIVER_NOPROMPT),SQL_HANDLE_DBC,conn)
    &&check(SQLAllocHandle(SQL_HANDLE_STMT,conn,&stmt),SQL_HANDLE_DBC,conn);
  if(success) {
    auto* query=reinterpret_cast<SQLWCHAR*>(const_cast<char16_t*>(u"SELECT ?::int, '😀'::text"));
    SQLINTEGER input=73,output=0; SQLLEN indicator=sizeof(input);
    success=check(SQLPrepareW(stmt,query,SQL_NTS),SQL_HANDLE_STMT,stmt)
      &&check(SQLBindParameter(stmt,1,SQL_PARAM_INPUT,SQL_C_SLONG,SQL_INTEGER,0,0,&input,0,&indicator),SQL_HANDLE_STMT,stmt)
      &&check(SQLExecute(stmt),SQL_HANDLE_STMT,stmt)
      &&check(SQLFetch(stmt),SQL_HANDLE_STMT,stmt)
      &&check(SQLGetData(stmt,1,SQL_C_SLONG,&output,0,nullptr),SQL_HANDLE_STMT,stmt)
      &&output==73;
    SQLWCHAR value[8]{};
    success=success&&check(SQLGetData(stmt,2,SQL_C_WCHAR,value,sizeof(value),&indicator),SQL_HANDLE_STMT,stmt)
      &&value[0]==0xd83d&&value[1]==0xde00&&value[2]==0&&indicator==4;
  }
  if(stmt)SQLFreeHandle(SQL_HANDLE_STMT,stmt);
  if(conn){SQLDisconnect(conn);SQLFreeHandle(SQL_HANDLE_DBC,conn);}
  if(env)SQLFreeHandle(SQL_HANDLE_ENV,env);
  if(success)std::cout<<"External ODBC manager PostgreSQL integration passed\n";
  return success?0:1;
}
