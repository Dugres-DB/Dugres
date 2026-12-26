#include "postgres.h"

#include "catalog/pg_type_d.h"
#include "common/pg_prng.h"
#include "fmgr.h"
#include "miscadmin.h"
#include "optimizer/planner.h"
#include "storage/latch.h"
#include "utils/array.h"
#include "utils/builtins.h"
#include "utils/guc.h"
#include "utils/jsonb.h"
#include "utils/lsyscache.h"
#include "utils/timestamp.h"
#include "utils/wait_event.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

#include "plan_ir.pb-c.h"
#include "dugres/bridge.h"
#include "dugres/planner.h"
#include "dugres/column_storage.h"
#include "dugres/column_am.h"
#include "dugres/delta.h"

PG_MODULE_MAGIC;

PG_FUNCTION_INFO_V1(dugres_version);
PG_FUNCTION_INFO_V1(dugres_status);
PG_FUNCTION_INFO_V1(dugres_sum);
PG_FUNCTION_INFO_V1(dugres_count);

#define DE_PROTOCOL_VERSION 1
#define DE_FRAME_MAX (8U * 1024U * 1024U)

static planner_hook_type previous_planner_hook = NULL;
static bool bridge_enabled = true;
static bool engine_allow_spill = false;
static char *engine_socket_path = NULL;
static int engine_timeout_ms = 10000;
static int engine_memory_limit_mb = 64;
static uint64 plans_seen = 0;
static uint64 queries_completed = 0;
static uint64 next_query_id = 1;
static bool last_verified_velox = false;

void _PG_init(void);
void _PG_fini(void);

static PlannedStmt *
bridge_planner(Query *parse, const char *query_string, int cursor_options,
               ParamListInfo bound_params)
{
    PlannedStmt *result;

    if (bridge_enabled)
        plans_seen++;

    if (previous_planner_hook != NULL)
        result = previous_planner_hook(parse, query_string, cursor_options,
                                       bound_params);
    else
        result = standard_planner(parse, query_string, cursor_options, bound_params);
    if (bridge_enabled)
        dugres_plan_statement(result, parse);
    return result;
}

void
_PG_init(void)
{
    DefineCustomBoolVariable("dugres.enabled",
                             "Enable supported relational query execution in the DUGRES engine.", NULL,
                             &bridge_enabled, true, PGC_USERSET, 0,
                             NULL, NULL, NULL);
    DefineCustomBoolVariable("dugres.allow_spill",
                             "Allow engine operators to spill to its configured private directory.", NULL,
                             &engine_allow_spill, false, PGC_USERSET, 0,
                             NULL, NULL, NULL);
    DefineCustomStringVariable("dugres.socket_path",
                               "Local vector engine Unix socket.", NULL,
                               &engine_socket_path,
                               "/var/run/dugres/vexd.sock",
                               PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("dugres.timeout_ms",
                            "Maximum local engine request duration.", NULL,
                            &engine_timeout_ms, 10000, 1, 600000,
                            PGC_USERSET, GUC_UNIT_MS, NULL, NULL, NULL);
    DefineCustomIntVariable("dugres.memory_limit_mb",
                            "Requested engine memory quota in megabytes.", NULL,
                            &engine_memory_limit_mb, 64, 1, 1024,
                            PGC_SUSET, GUC_UNIT_MB, NULL, NULL, NULL);
    de_storage_init();
    de_delta_init();
    de_tableam_init();
    dugres_planner_init();
    previous_planner_hook = planner_hook;
    planner_hook = bridge_planner;
}

void
_PG_fini(void)
{
    de_tableam_fini();
    if (planner_hook == bridge_planner)
        planner_hook = previous_planner_hook;
}

Datum
dugres_version(PG_FUNCTION_ARGS)
{
    PG_RETURN_TEXT_P(cstring_to_text("DUGRES development"));
}

Datum
dugres_status(PG_FUNCTION_ARGS)
{
    char *json = psprintf("{\"build\":\"development\","
                          "\"engine\":\"velox-required\","
                          "\"last_verified_backend\":\"%s\","
                          "\"planner\":\"custom-scan-with-postgresql-fallback\","
                          "\"storage\":\"immutable-column-segments\","
                          "\"enabled\":%s,"
                          "\"backend_plans_seen\":%llu,"
                          "\"backend_engine_queries_completed\":%llu,"
                          "\"column_cached_builtin_rows\":%llu,"
                          "\"column_context_rows\":%llu}",
                          last_verified_velox ? "Velox" : "unverified",
                          bridge_enabled ? "true" : "false",
                          (unsigned long long) plans_seen,
                          (unsigned long long) queries_completed,
                          (unsigned long long) de_segment_cached_builtin_rows(),
                          (unsigned long long) de_segment_context_rows());

    PG_RETURN_DATUM(DirectFunctionCall1(jsonb_in, CStringGetDatum(json)));
}

static void
wait_for_socket(int fd, bool writing, TimestampTz started)
{
    long elapsed;
    long remaining;

    CHECK_FOR_INTERRUPTS();
    elapsed = TimestampDifferenceMilliseconds(started, GetCurrentTimestamp());
    remaining = engine_timeout_ms - elapsed;
    if (remaining <= 0)
        ereport(ERROR,
                (errcode(ERRCODE_QUERY_CANCELED),
                 errmsg("DUGRES request timed out")));

    (void) WaitLatchOrSocket(MyLatch,
                            WL_LATCH_SET | WL_EXIT_ON_PM_DEATH | WL_TIMEOUT |
                            (writing ? WL_SOCKET_WRITEABLE : WL_SOCKET_READABLE),
                            fd, remaining, PG_WAIT_EXTENSION);
    ResetLatch(MyLatch);
    CHECK_FOR_INTERRUPTS();
}

static void
wait_for_connect_retry(TimestampTz started)
{
    long remaining;
    long delay;

    CHECK_FOR_INTERRUPTS();
    remaining = engine_timeout_ms -
                TimestampDifferenceMilliseconds(started, GetCurrentTimestamp());
    if (remaining <= 0)
        ereport(ERROR, (errcode(ERRCODE_QUERY_CANCELED),
                        errmsg("DUGRES request timed out while waiting for the engine queue")));
    /* An AF_UNIX socket whose connect returned EAGAIN can appear writable
     * without being connected. Waiting on that socket would spin. A latch
     * wait keeps overload retries bounded, jittered and interruptible. */
    delay = Min(remaining, 5L + (long) (pg_prng_uint32(&pg_global_prng_state) % 16));
    (void) WaitLatch(MyLatch, WL_LATCH_SET | WL_EXIT_ON_PM_DEATH | WL_TIMEOUT,
                     delay, PG_WAIT_EXTENSION);
    ResetLatch(MyLatch);
    CHECK_FOR_INTERRUPTS();
}

static void
transfer_bytes(int fd, void *buffer, size_t length, bool writing,
               TimestampTz started)
{
    size_t offset = 0;

    while (offset < length)
    {
        ssize_t count;

        CHECK_FOR_INTERRUPTS();
        if (TimestampDifferenceMilliseconds(started, GetCurrentTimestamp()) >=
            engine_timeout_ms)
            ereport(ERROR,
                    (errcode(ERRCODE_QUERY_CANCELED),
                     errmsg("DUGRES request timed out")));
        if (writing)
            count = send(fd, (char *) buffer + offset, length - offset,
                         MSG_NOSIGNAL);
        else
            count = recv(fd, (char *) buffer + offset, length - offset, 0);
        if (count > 0)
        {
            offset += (size_t) count;
            continue;
        }
        if (count == 0)
            ereport(ERROR,
                    (errcode(ERRCODE_CONNECTION_FAILURE),
                     errmsg("DUGRES closed the connection unexpectedly")));
        if (errno == EINTR)
            continue;
        if (errno == EAGAIN || errno == EWOULDBLOCK)
        {
            wait_for_socket(fd, writing, started);
            continue;
        }
        ereport(ERROR,
                (errcode(ERRCODE_CONNECTION_FAILURE),
                 errmsg("DUGRES socket transfer failed: %m")));
    }
}

static void *
protobuf_allocate(void *allocator_data, size_t size)
{
    (void) allocator_data;
    return palloc(size);
}

static void
protobuf_release(void *allocator_data, void *pointer)
{
    (void) allocator_data;
    if (pointer != NULL)
        pfree(pointer);
}

bool
dugres_bridge_enabled(void)
{
    return bridge_enabled;
}

int
dugres_bridge_timeout_ms(void)
{
    return engine_timeout_ms;
}

void
dugres_free_response(Dugres__QueryResponse *response)
{
    ProtobufCAllocator allocator = {protobuf_allocate, protobuf_release, NULL};
    if (response != NULL)
        dugres__query_response__free_unpacked(response, &allocator);
}

Dugres__QueryResponse *
dugres_exchange_request(Dugres__QueryRequest *request)
{
    return dugres_exchange_request_until(request, GetCurrentTimestamp());
}

Dugres__QueryResponse *
dugres_exchange_request_until(Dugres__QueryRequest *request, TimestampTz started)
{
    Dugres__QueryResponse *response = NULL;
    ProtobufCAllocator allocator = {protobuf_allocate, protobuf_release, NULL};
    unsigned char *request_bytes;
    unsigned char *response_bytes;
    size_t request_length;
    uint32 frame_length;
    uint32 response_length;
    volatile int fd = -1;
    long remaining = engine_timeout_ms -
                     TimestampDifferenceMilliseconds(started, GetCurrentTimestamp());
    struct sockaddr_un address;

    if (remaining <= 0)
        ereport(ERROR, (errcode(ERRCODE_QUERY_CANCELED),
                        errmsg("DUGRES request timed out")));
    request->version = request->plan != NULL ? 2 : DE_PROTOCOL_VERSION;
    request->query_id = next_query_id++;
    request->memory_limit_bytes = (uint64) engine_memory_limit_mb * 1024 * 1024;
    request->timeout_ms = remaining;
    request->allow_spill = engine_allow_spill;
    request_length = dugres__query_request__get_packed_size(request);
    if (request_length > DE_FRAME_MAX)
        ereport(ERROR,
                (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                 errmsg("DUGRES encoded request exceeds 8 MiB")));
    request_bytes = palloc(request_length);
    dugres__query_request__pack(request, request_bytes);

    memset(&address, 0, sizeof(address));
    address.sun_family = AF_UNIX;
    if (strlen(engine_socket_path) >= sizeof(address.sun_path))
        ereport(ERROR,
                (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                 errmsg("DUGRES socket path is too long")));
    strlcpy(address.sun_path, engine_socket_path, sizeof(address.sun_path));

    PG_TRY();
    {
        int connect_status;

        fd = socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
        if (fd < 0)
            ereport(ERROR,
                    (errcode(ERRCODE_CONNECTION_FAILURE),
                     errmsg("Could not create DUGRES socket: %m")));
        for (;;)
        {
            CHECK_FOR_INTERRUPTS();
            connect_status = connect(fd, (struct sockaddr *) &address, sizeof(address));
            if (connect_status == 0)
                break;
            if (errno == EINTR)
                continue;
            if (errno != EAGAIN && errno != EWOULDBLOCK)
                break;
            wait_for_connect_retry(started);
        }
        if (connect_status < 0 && errno == EINPROGRESS)
        {
            int socket_error = 0;
            socklen_t error_length = sizeof(socket_error);

            wait_for_socket(fd, true, started);
            if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &socket_error,
                           &error_length) != 0)
                ereport(ERROR,
                        (errcode(ERRCODE_CONNECTION_FAILURE),
                         errmsg("Could not inspect DUGRES connection: %m")));
            if (socket_error != 0)
            {
                errno = socket_error;
                ereport(ERROR,
                        (errcode(ERRCODE_CONNECTION_FAILURE),
                         errmsg("Could not connect to DUGRES: %m")));
            }
        }
        else if (connect_status < 0)
            ereport(ERROR,
                    (errcode(ERRCODE_CONNECTION_FAILURE),
                     errmsg("Could not connect to DUGRES: %m"),
                     errhint("Check vexd and dugres.socket_path.")));

        frame_length = htonl((uint32) request_length);
        transfer_bytes(fd, &frame_length, sizeof(frame_length), true, started);
        transfer_bytes(fd, request_bytes, request_length, true, started);
        transfer_bytes(fd, &frame_length, sizeof(frame_length), false, started);
        response_length = ntohl(frame_length);
        if (response_length == 0 || response_length > DE_FRAME_MAX)
            ereport(ERROR,
                    (errcode(ERRCODE_PROTOCOL_VIOLATION),
                     errmsg("DUGRES returned an invalid frame length")));
        response_bytes = palloc(response_length);
        transfer_bytes(fd, response_bytes, response_length, false, started);
        close(fd);
        fd = -1;

        response = dugres__query_response__unpack(&allocator,
                                                     response_length,
                                                     response_bytes);
        if (response == NULL)
            ereport(ERROR,
                    (errcode(ERRCODE_PROTOCOL_VIOLATION),
                     errmsg("DUGRES returned invalid protobuf")));
        if (response->version != request->version ||
            response->query_id != request->query_id)
            ereport(ERROR,
                    (errcode(ERRCODE_PROTOCOL_VIOLATION),
                     errmsg("DUGRES response version or query ID mismatch")));
        last_verified_velox = response->engine_backend != NULL &&
                              strcmp(response->engine_backend, "Velox") == 0;
        if (request->plan != NULL && !last_verified_velox)
            ereport(ERROR,
                    (errcode(ERRCODE_PROTOCOL_VIOLATION),
                     errmsg("DUGRES relational requests require the Velox backend")));
        if (response->error != NULL && response->error[0] != '\0')
            ereport(ERROR,
                    (errcode(ERRCODE_EXTERNAL_ROUTINE_EXCEPTION),
                     errmsg("DUGRES execution failed: %s", response->error)));
        pfree(response_bytes);
        queries_completed++;
    }
    PG_CATCH();
    {
        if (fd >= 0)
            close(fd);
        PG_RE_THROW();
    }
    PG_END_TRY();

    pfree(request_bytes);
    return response;
}

static Datum
execute_array(FunctionCallInfo fcinfo, Dugres__Aggregate aggregate)
{
    ArrayType *array = PG_GETARG_ARRAYTYPE_P(0);
    Datum *elements;
    bool *nulls;
    int element_count;
    int16 element_length;
    bool element_by_value;
    char element_alignment;
    int i;
    size_t value_count = 0;
    Dugres__QueryRequest request = DUGRES__QUERY_REQUEST__INIT;
    Dugres__QueryResponse *response;
    int64 result;
    bool has_result;

    get_typlenbyvalalign(INT8OID, &element_length, &element_by_value,
                        &element_alignment);
    element_count = ArrayGetNItems(ARR_NDIM(array), ARR_DIMS(array));
    if ((size_t) element_count > DE_FRAME_MAX / sizeof(int64))
        ereport(ERROR,
                (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                 errmsg("DUGRES input array exceeds the request limit")));
    deconstruct_array(array, INT8OID, element_length, element_by_value,
                      element_alignment, &elements, &nulls, &element_count);
    request.values = palloc(sizeof(int64) * Max(element_count, 1));
    for (i = 0; i < element_count; i++)
        if (!nulls[i])
            request.values[value_count++] = DatumGetInt64(elements[i]);
    request.n_values = value_count;
    request.aggregate = aggregate;
    response = dugres_exchange_request(&request);
    result = response->result;
    has_result = response->has_result;
    dugres_free_response(response);
    pfree(request.values);
    if (elements != NULL)
        pfree(elements);
    if (nulls != NULL)
        pfree(nulls);
    PG_FREE_IF_COPY(array, 0);
    if (!has_result)
        PG_RETURN_NULL();
    PG_RETURN_INT64(result);
}

Datum
dugres_sum(PG_FUNCTION_ARGS)
{
    return execute_array(fcinfo, DUGRES__AGGREGATE__SUM);
}

Datum
dugres_count(PG_FUNCTION_ARGS)
{
    return execute_array(fcinfo, DUGRES__AGGREGATE__COUNT);
}
