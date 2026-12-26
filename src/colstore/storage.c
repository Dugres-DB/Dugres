#include "postgres.h"

#include "access/htup_details.h"
#include "catalog/pg_type_d.h"
#include "dugres/column_storage.h"
#include "fmgr.h"
#include "lib/stringinfo.h"
#include "miscadmin.h"
#include "mb/pg_wchar.h"
#include "port/pg_crc32c.h"
#include "storage/fd.h"
#include "utils/builtins.h"
#include "utils/date.h"
#include "utils/guc.h"
#include "utils/jsonb.h"
#include "utils/lsyscache.h"
#include "utils/memutils.h"
#include "utils/numeric.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <openssl/crypto.h>
#include <openssl/evp.h>
#include <sys/stat.h>
#include <unistd.h>
#include <zstd.h>

#define DE_HEADER 128U
#define DE_COLUMN_HEADER 56U
#define DE_MAX_BYTES (64U * 1024U * 1024U)
#define DE_MAX_ROWS 65536U
#define DE_ENCRYPTED 1U
#define DE_DROPPED 1U
#define DE_HAS_ZONE 2U
#define DE_BINARY 0U
#define DE_INTEGER 1U
#define DE_INTEGER_RLE 2U
#define DE_DECIMAL 3U
#define DE_DECIMAL_RLE 4U
#define DE_ZSTD 1U
#define DE_CACHE_SLOTS 256U
#define DE_CACHED_BUILTIN_COLUMNS 64U

typedef struct DeColumn
{
    Oid type;
    int32 typmod;
    uint32 flags;
    uint8 encoding;
    uint8 width;
    uint8 compression;
    uint32 null_bytes;
    uint32 offset_bytes;
    uint32 raw_bytes;
    uint32 stored_bytes;
    uint64 data_offset;
    int64 minimum;
    int64 maximum;
    char *raw;
    Oid receive_function;
    Oid io_parameter;
    /* Plain coefficients stay narrowed; only RLE values need expansion. */
    int64 *integers;
} DeColumn;

typedef struct DeDecoded
{
    char id[33];
    uint32 rows;
    uint32 columns;
    uint32 flags;
    Size bytes;
    DeColumn *column;
} DeDecoded;

static char *archive_directory;
static char *segment_key_file;
static int segment_cache_mb = 64;
static int segment_compression_level = 3;
static int segment_max_rows = DE_MAX_ROWS;
static int segment_write_mb = 64;
static int segment_decode_mb = 64;
static uint64 cached_builtin_rows;
static uint64 context_rows;
typedef struct DeCacheSlot
{
    DeDecoded *segment;
    MemoryContext context;
    Size bytes;
    uint64 used;
} DeCacheSlot;

static DeCacheSlot segment_cache_slots[DE_CACHE_SLOTS];
static DeCacheSlot *segment_cache_recent;
static DeCacheSlot *segment_cache_available;
static uint64 segment_cache_clock;
static uint64 segment_cache_bytes;
static uint64 segment_cache_generation;

/* Generic PostgreSQL binary send/receive formats are not a cross-cluster ABI.
 * Explicit little endian metadata and integer payloads are portable, but custom
 * types can use native representations.  Record and check the producing ABI,
 * PostgreSQL major, database encoding and type OIDs rather than promise more.
 */
static uint8
storage_byte_order(void)
{
    const uint16 value = 1;

    return *((const unsigned char *) &value) == 1 ? 1 : 2;
}

PG_FUNCTION_INFO_V1(dugres_segment_info);
Datum dugres_segment_info(PG_FUNCTION_ARGS);

static void
de_check(bool condition, const char *message)
{
    if (!condition)
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("DUGRES column segment: %s", message)));
}

static void
put_le(char *destination, uint64 value, unsigned width)
{
    unsigned i;

    for (i = 0; i < width; ++i)
        destination[i] = (char) (value >> (i * 8));
}

static uint64
get_le(const char *source, unsigned width)
{
    uint64 result = 0;
    unsigned i;

    for (i = 0; i < width; ++i)
        result |= ((uint64) (unsigned char) source[i]) << (i * 8);
    return result;
}

static int64
get_signed(const char *source, unsigned width)
{
    uint64 bits = get_le(source, width);
    int64 result;

    if (width < 8 && (bits & (((uint64) 1) << (width * 8 - 1))))
        bits |= UINT64_MAX << (width * 8);
    memcpy(&result, &bits, sizeof(result));
    return result;
}

static uint8
integer_width(int64 minimum, int64 maximum)
{
    if (minimum >= INT8_MIN && maximum <= INT8_MAX)
        return 1;
    if (minimum >= INT16_MIN && maximum <= INT16_MAX)
        return 2;
    if (minimum >= INT32_MIN && maximum <= INT32_MAX)
        return 4;
    return 8;
}

static bool
integer_type(Oid type)
{
    return type == INT2OID || type == INT4OID || type == INT8OID;
}

static bool
narrowed_type(Oid type)
{
    return integer_type(type) || type == DATEOID;
}

/* Numeric typmods store precision and a signed eleven-bit scale. The
 * coefficient is exact and bounded by 10^precision, including negative scales
 * and scales larger than precision. Other numeric representations keep their
 * PostgreSQL binary format; in particular domains retain their receive checks.
 */
static bool
decimal_typmod(int32 typmod, int *precision, int *scale)
{
    uint32 packed;

    if (typmod < VARHDRSZ)
        return false;
    packed = (uint32) (typmod - VARHDRSZ);
    *precision = (packed >> 16) & 0xffff;
    *scale = ((int) (packed & 0x7ff) ^ 1024) - 1024;
    return (packed & 0xf800) == 0 && *precision >= 1 && *precision <= 18 &&
           *scale >= NUMERIC_MIN_SCALE && *scale <= NUMERIC_MAX_SCALE;
}

static int64
decimal_limit(int precision)
{
    int64 result = 1;

    while (precision-- > 0)
        result *= 10;
    return result;
}

static bool
decimal_encoding(uint8 encoding)
{
    return encoding == DE_DECIMAL || encoding == DE_DECIMAL_RLE;
}

static bool
plain_encoding(uint8 encoding)
{
    return encoding == DE_INTEGER || encoding == DE_DECIMAL;
}

/* PostgreSQL's external NUMERIC format uses network-order uint16 fields and
 * base-10000 digits. Use its send/receive API rather than private NumericData
 * structs, decimal text or floating point. A precision-18 coefficient needs
 * at most six groups after padding by at most three decimal zeroes. */
static uint16
numeric_network16(const unsigned char *bytes)
{
    return ((uint16) bytes[0] << 8) | bytes[1];
}

static void
numeric_put_network16(char *bytes, uint16 value)
{
    bytes[0] = (char) (value >> 8);
    bytes[1] = (char) value;
}

static bool
decimal_coefficient(Datum datum, int precision, int scale, int64 *coefficient)
{
    bytea *wire = DatumGetByteaP(DirectFunctionCall1(numeric_send, datum));
    const unsigned char *bytes = (const unsigned char *) VARDATA_ANY(wire);
    Size length = VARSIZE_ANY_EXHDR(wire);
    uint16 digits;
    uint16 sign;
    int exponent;
    int position;
    uint32 divisor = 1;
    uint32 remainder = 0;
    uint64 value = 0;
    uint64 limit = (uint64) decimal_limit(precision);
    bool valid = false;

    if (length < 8)
        goto done;
    digits = numeric_network16(bytes);
    sign = numeric_network16(bytes + 4);
    if (digits > 6 || length != 8U + 2U * digits ||
        (sign != 0 && sign != 0x4000) ||
        numeric_network16(bytes + 6) != (uint16) Max(scale, 0))
        goto done;
    if (digits == 0)
    {
        *coefficient = 0;
        valid = true;
        goto done;
    }
    exponent = ((int) (int16) numeric_network16(bytes + 2) - digits + 1) * 4 + scale;
    /* Normalized finite values coerced to the declared typmod have at most
     * three alignment zeroes. Unexpected forms retain binary fallback. */
    if (exponent < -3 || exponent > 18)
        goto done;
    for (position = exponent; position < 0; ++position)
        divisor *= 10;
    for (position = 0; position < digits; ++position)
    {
        uint32 digit = numeric_network16(bytes + 8 + position * 2);
        uint32 combined;
        uint32 quotient;

        if (digit >= 10000)
            goto done;
        combined = remainder * 10000 + digit;
        quotient = combined / divisor;
        remainder = combined % divisor;
        if (quotient >= limit || value > (limit - 1 - quotient) / 10000)
            goto done;
        value = value * 10000 + quotient;
    }
    if (remainder != 0)
        goto done;
    for (position = 0; position < exponent; ++position)
    {
        if (value > (limit - 1) / 10)
            goto done;
        value *= 10;
    }
    *coefficient = sign == 0x4000 ? -(int64) value : (int64) value;
    valid = true;
done:
    pfree(wire);
    return valid;
}

static Datum
decimal_datum(int64 coefficient, int32 typmod)
{
    int precision;
    int scale;
    uint16 digits[6];
    uint64 magnitude;
    uint32 multiplier = 1;
    uint32 carry = 0;
    int count = 0;
    int padding;
    int weight;
    int position;
    char wire[8 + 2 * lengthof(digits)];
    StringInfoData input;
    Datum result;

    de_check(decimal_typmod(typmod, &precision, &scale), "invalid decimal typmod");
    de_check(coefficient > -decimal_limit(precision) && coefficient < decimal_limit(precision),
             "decimal coefficient exceeds declared precision");
    magnitude = (uint64) (coefficient < 0 ? -coefficient : coefficient);
    while (magnitude != 0)
    {
        digits[count++] = magnitude % 10000;
        magnitude /= 10000;
    }
    padding = (4 - ((scale % 4 + 4) % 4)) % 4;
    for (position = 0; position < padding; ++position)
        multiplier *= 10;
    for (position = 0; position < count; ++position)
    {
        uint32 value = (uint32) digits[position] * multiplier + carry;

        digits[position] = value % 10000;
        carry = value / 10000;
    }
    if (carry != 0)
    {
        de_check(count < lengthof(digits), "decimal digit buffer overflow");
        digits[count++] = (uint16) carry;
    }
    weight = count == 0 ? 0 : (count - 1) + (-scale - padding) / 4;
    numeric_put_network16(wire, (uint16) count);
    numeric_put_network16(wire + 2, (uint16) weight);
    numeric_put_network16(wire + 4, coefficient < 0 ? 0x4000 : 0);
    numeric_put_network16(wire + 6, (uint16) Max(scale, 0));
    for (position = 0; position < count; ++position)
        numeric_put_network16(wire + 8 + position * 2, digits[count - position - 1]);
    input.data = wire;
    input.len = 8 + count * 2;
    input.maxlen = sizeof(wire);
    input.cursor = 0;
    result = DirectFunctionCall3(numeric_recv, PointerGetDatum(&input),
                                 ObjectIdGetDatum(InvalidOid), Int32GetDatum(typmod));
    de_check(input.cursor == input.len, "numeric receive left unread coefficient bytes");
    return result;
}

static void
check_id(const char *id)
{
    unsigned i;

    if (strlen(id) != 32)
        ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                        errmsg("DUGRES segment ID must contain 32 lowercase hexadecimal characters")));
    for (i = 0; i < 32; ++i)
        if (!((id[i] >= '0' && id[i] <= '9') ||
              (id[i] >= 'a' && id[i] <= 'f')))
            ereport(ERROR, (errcode(ERRCODE_INVALID_PARAMETER_VALUE),
                            errmsg("DUGRES segment ID contains an invalid character")));
}

static void
new_id(char id[33])
{
    unsigned char random[16];
    static const char digits[] = "0123456789abcdef";
    unsigned i;

    if (!pg_strong_random(random, sizeof(random)))
        ereport(ERROR, (errmsg("could not generate DUGRES segment ID")));
    for (i = 0; i < sizeof(random); ++i)
    {
        id[i * 2] = digits[random[i] >> 4];
        id[i * 2 + 1] = digits[random[i] & 15];
    }
    id[32] = '\0';
}

static void
put_id(char *destination, const char *id)
{
    unsigned i;

    check_id(id);
    for (i = 0; i < 16; ++i)
    {
        unsigned high = id[i * 2] <= '9' ? id[i * 2] - '0' : id[i * 2] - 'a' + 10;
        unsigned low = id[i * 2 + 1] <= '9' ? id[i * 2 + 1] - '0' : id[i * 2 + 1] - 'a' + 10;

        destination[i] = (char) ((high << 4) | low);
    }
}

static uint32
segment_crc(const char *data, Size length)
{
    pg_crc32c crc;
    static const uint32 zero = 0;

    de_check(length >= DE_HEADER, "truncated header");
    INIT_CRC32C(crc);
    COMP_CRC32C(crc, data, 48);
    COMP_CRC32C(crc, &zero, sizeof(zero));
    COMP_CRC32C(crc, data + 52, length - 52);
    FIN_CRC32C(crc);
    return (uint32) crc;
}

/* Every path component is checked before use; DataDir is PostgreSQL's trust root. */
static void
ensure_directory(const char *path)
{
    char *copy = pstrdup(path);
    char *cursor;

    for (cursor = copy + (copy[0] == '/' ? 1 : 0); ; ++cursor)
    {
        if (*cursor == '/' || *cursor == '\0')
        {
            char saved = *cursor;
            struct stat status;
            bool created = false;

            *cursor = '\0';
            if (copy[0] != '\0')
            {
                if (mkdir(copy, 0700) == 0)
                    created = true;
                else if (errno != EEXIST)
                    ereport(ERROR, (errcode_for_file_access(),
                                    errmsg("could not create DUGRES segment directory \"%s\": %m", copy)));
                if (lstat(copy, &status) < 0 || !S_ISDIR(status.st_mode))
                    ereport(ERROR, (errcode_for_file_access(),
                                    errmsg("DUGRES segment directory must not contain a symlink: \"%s\"", copy)));
                if (created)
                {
                    char *parent = pstrdup(copy);
                    char *slash = strrchr(parent, '/');

                    fsync_fname(copy, true);
                    if (slash != NULL)
                    {
                        if (slash == parent)
                            slash[1] = '\0';
                        else
                            *slash = '\0';
                    }
                    else
                    {
                        pfree(parent);
                        parent = pstrdup(".");
                    }
                    fsync_fname(parent, true);
                    pfree(parent);
                }
            }
            *cursor = saved;
            if (saved == '\0')
                break;
        }
    }
    pfree(copy);
}

static char *
directory_path(bool archive)
{
    char *result;

    if (archive && archive_directory != NULL && archive_directory[0] != '\0')
        result = psprintf("%s/%u", archive_directory, MyDatabaseId);
    else
        result = psprintf("%s/%s/%u", DataDir,
                          archive ? "dugres_archive" : "dugres_segments", MyDatabaseId);
    ensure_directory(result);
    return result;
}

static bytea *
read_path(const char *path, bool missing_ok)
{
    int fd = OpenTransientFile(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | PG_BINARY);
    bytea *result = NULL;

    if (fd < 0)
    {
        if (missing_ok && errno == ENOENT)
            return NULL;
        ereport(ERROR, (errcode_for_file_access(),
                        errmsg("could not open DUGRES segment \"%s\": %m", path)));
    }
    PG_TRY();
    {
        struct stat status;
        Size length;
        Size done = 0;

        if (fstat(fd, &status) < 0)
            ereport(ERROR, (errcode_for_file_access(), errmsg("could not stat DUGRES segment: %m")));
        de_check(S_ISREG(status.st_mode), "file is not regular");
        de_check(status.st_size >= DE_HEADER && status.st_size <= DE_MAX_BYTES,
                 "file length is outside the supported bounds");
        length = (Size) status.st_size;
        result = palloc(length + VARHDRSZ);
        SET_VARSIZE(result, length + VARHDRSZ);
        while (done < length)
        {
            ssize_t count = read(fd, VARDATA(result) + done, length - done);

            CHECK_FOR_INTERRUPTS();
            if (count < 0 && errno == EINTR)
                continue;
            if (count < 0)
                ereport(ERROR, (errcode_for_file_access(), errmsg("could not read DUGRES segment: %m")));
            de_check(count > 0, "file was truncated while reading");
            done += count;
        }
        {
            char extra;
            ssize_t count;

            do { count = read(fd, &extra, 1); } while (count < 0 && errno == EINTR);
            if (count < 0)
                ereport(ERROR, (errcode_for_file_access(), errmsg("could not finish reading DUGRES segment: %m")));
            de_check(count == 0, "file changed while reading");
        }
    }
    PG_CATCH();
    {
        CloseTransientFile(fd);
        PG_RE_THROW();
    }
    PG_END_TRY();
    CloseTransientFile(fd);
    return result;
}

static void
read_key(unsigned char key[32])
{
    int fd;
    struct stat status;
    Size done = 0;
    bool valid = true;

    if (segment_key_file == NULL || segment_key_file[0] == '\0')
        ereport(ERROR, (errcode(ERRCODE_CONFIG_FILE_ERROR),
                        errmsg("encrypted DUGRES segments require dugres.segment_key_file")));
    fd = OpenTransientFile(segment_key_file, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | PG_BINARY);
    if (fd < 0)
        ereport(ERROR, (errcode_for_file_access(), errmsg("could not open DUGRES segment key: %m")));
    if (fstat(fd, &status) < 0 || !S_ISREG(status.st_mode) ||
        status.st_size != 32 || (status.st_mode & 077) != 0 || status.st_uid != geteuid())
    {
        CloseTransientFile(fd);
        ereport(ERROR, (errcode(ERRCODE_CONFIG_FILE_ERROR),
                        errmsg("DUGRES segment key must be a private 32-byte regular file owned by PostgreSQL")));
    }
    while (done < 32)
    {
        ssize_t count = read(fd, key + done, 32 - done);

        if (count < 0 && errno == EINTR)
            continue;
        if (count <= 0)
        {
            valid = false;
            break;
        }
        done += count;
    }
    if (valid)
    {
        unsigned char extra;
        ssize_t count;

        do { count = read(fd, &extra, 1); } while (count < 0 && errno == EINTR);
        valid = count == 0;
    }
    CloseTransientFile(fd);
    if (!valid)
    {
        OPENSSL_cleanse(key, 32);
        ereport(ERROR, (errmsg("could not read the complete DUGRES segment key")));
    }
}

static void
crypt_body(char *header, char *body, Size length, bool encrypt)
{
    unsigned char key[32];
    char aad[DE_HEADER];
    unsigned char *output = palloc(length + 16);
    EVP_CIPHER_CTX *context;
    int count = 0;
    int final_count = 0;
    int ok;

    read_key(key);
    memcpy(aad, header, DE_HEADER);
    memset(aad + 48, 0, 4);
    memset(aad + 68, 0, 16);
    context = EVP_CIPHER_CTX_new();
    if (context == NULL)
    {
        OPENSSL_cleanse(key, sizeof(key));
        ereport(ERROR, (errmsg("could not allocate DUGRES encryption context")));
    }
    if (encrypt)
    {
        ok = EVP_EncryptInit_ex(context, EVP_aes_256_gcm(), NULL, NULL, NULL) == 1 &&
             EVP_CIPHER_CTX_ctrl(context, EVP_CTRL_GCM_SET_IVLEN, 12, NULL) == 1 &&
             EVP_EncryptInit_ex(context, NULL, NULL, key, (unsigned char *) header + 56) == 1 &&
             EVP_EncryptUpdate(context, NULL, &count, (unsigned char *) aad, DE_HEADER) == 1 &&
             EVP_EncryptUpdate(context, output, &count, (unsigned char *) body, (int) length) == 1 &&
             EVP_EncryptFinal_ex(context, output + count, &final_count) == 1 &&
             EVP_CIPHER_CTX_ctrl(context, EVP_CTRL_GCM_GET_TAG, 16, header + 68) == 1;
    }
    else
    {
        ok = EVP_DecryptInit_ex(context, EVP_aes_256_gcm(), NULL, NULL, NULL) == 1 &&
             EVP_CIPHER_CTX_ctrl(context, EVP_CTRL_GCM_SET_IVLEN, 12, NULL) == 1 &&
             EVP_DecryptInit_ex(context, NULL, NULL, key, (unsigned char *) header + 56) == 1 &&
             EVP_DecryptUpdate(context, NULL, &count, (unsigned char *) aad, DE_HEADER) == 1 &&
             EVP_DecryptUpdate(context, output, &count, (unsigned char *) body, (int) length) == 1 &&
             EVP_CIPHER_CTX_ctrl(context, EVP_CTRL_GCM_SET_TAG, 16, header + 68) == 1 &&
             EVP_DecryptFinal_ex(context, output + count, &final_count) == 1;
    }
    EVP_CIPHER_CTX_free(context);
    OPENSSL_cleanse(key, sizeof(key));
    if (!ok || (Size) (count + final_count) != length)
    {
        OPENSSL_cleanse(output, length + 16);
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("DUGRES segment AES-256-GCM %s failed", encrypt ? "encryption" : "authentication")));
    }
    memcpy(body, output, length);
    OPENSSL_cleanse(output, length + 16);
    pfree(output);
}

static bool
install_bytes(const char *directory, const char *id, const bytea *anchor)
{
    char temporary_id[33];
    char *path = psprintf("%s/%s.dcol", directory, id);
    char *temporary;
    volatile int fd;
    Size length = VARSIZE_ANY_EXHDR(anchor);
    Size done = 0;
    bool installed = true;

    check_id(id);
    new_id(temporary_id);
    temporary = psprintf("%s/.%s.%s.tmp", directory, id, temporary_id);
    fd = OpenTransientFilePerm(temporary, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | PG_BINARY, 0600);
    if (fd < 0)
        ereport(ERROR, (errcode_for_file_access(), errmsg("could not create DUGRES segment temporary file: %m")));
    PG_TRY();
    {
        while (done < length)
        {
            ssize_t count = write(fd, VARDATA_ANY(anchor) + done, length - done);

            CHECK_FOR_INTERRUPTS();
            if (count < 0 && errno == EINTR)
                continue;
            if (count <= 0)
                ereport(ERROR, (errcode_for_file_access(), errmsg("could not write DUGRES segment: %m")));
            done += count;
        }
        if (fchmod(fd, 0400) < 0 || pg_fsync(fd) < 0)
            ereport(ERROR, (errcode_for_file_access(), errmsg("could not seal DUGRES segment: %m")));
        CloseTransientFile(fd);
        fd = -1;
        if (link(temporary, path) < 0)
        {
            bytea *existing;

            if (errno != EEXIST)
                ereport(ERROR, (errcode_for_file_access(), errmsg("could not publish DUGRES segment: %m")));
            existing = read_path(path, false);
            de_check(VARSIZE_ANY_EXHDR(existing) == length &&
                     memcmp(VARDATA_ANY(existing), VARDATA_ANY(anchor), length) == 0,
                     "immutable segment ID collision or conflicting existing file");
            pfree(existing);
            installed = false;
        }
        if (unlink(temporary) < 0)
            ereport(ERROR, (errcode_for_file_access(), errmsg("could not remove DUGRES segment temporary file: %m")));
        fsync_fname(directory, true);
    }
    PG_CATCH();
    {
        if (fd >= 0)
            CloseTransientFile(fd);
        unlink(temporary);
        PG_RE_THROW();
    }
    PG_END_TRY();
    pfree(path);
    pfree(temporary);
    return installed;
}

static char *
column_raw(TupleDesc descriptor, TupleTableSlot **slots, uint32 rows,
           unsigned column_number, DeColumn *column, uint64 limit)
{
    Form_pg_attribute attribute = TupleDescAttr(descriptor, column_number);
    uint32 null_bytes = (rows + 7) / 8;
    uint32 row;
    bool has_value = false;
    int precision = 0;
    int scale = 0;
    bool decimal = attribute->atttypid == NUMERICOID &&
                   decimal_typmod(attribute->atttypmod, &precision, &scale);
    char *raw;

    memset(column, 0, sizeof(*column));
    column->type = attribute->atttypid;
    column->typmod = attribute->atttypmod;
    column->null_bytes = null_bytes;
    if (null_bytes > limit)
        ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                        errmsg("DUGRES segment exceeds dugres.segment_write_mb")));
    if (attribute->attisdropped)
    {
        column->flags = DE_DROPPED;
        column->raw_bytes = null_bytes;
        raw = palloc0(null_bytes);
        for (row = 0; row < rows; ++row)
            raw[row / 8] |= 1U << (row % 8);
        return raw;
    }
    if (narrowed_type(attribute->atttypid) || decimal)
    {
        int64 *values = palloc0(sizeof(int64) * rows);
        char *bitmap = palloc0(null_bytes);
        uint32 runs = 0;
        int64 previous = 0;
        bool pack = true;

        for (row = 0; row < rows; ++row)
        {
            Datum datum;
            bool is_null;

            datum = slot_getattr(slots[row], column_number + 1, &is_null);
            if (is_null)
                bitmap[row / 8] |= 1U << (row % 8);
            else
            {
                if (decimal)
                {
                    if (!decimal_coefficient(datum, precision, scale, &values[row]))
                    {
                        pack = false;
                        break;
                    }
                }
                else
                    values[row] = attribute->atttypid == INT2OID ? DatumGetInt16(datum) :
                              attribute->atttypid == INT4OID ? DatumGetInt32(datum) :
                              attribute->atttypid == DATEOID ? DatumGetDateADT(datum) : DatumGetInt64(datum);
                if (!has_value)
                    column->minimum = column->maximum = values[row];
                else
                {
                    column->minimum = Min(column->minimum, values[row]);
                    column->maximum = Max(column->maximum, values[row]);
                }
                has_value = true;
            }
            if (row == 0 || values[row] != previous)
                ++runs;
            previous = values[row];
        }
        if (pack)
        {
            column->width = has_value ? integer_width(column->minimum, column->maximum) : 1;
            column->encoding = ((uint64) runs * (column->width + 4) < (uint64) rows * column->width)
                               ? (decimal ? DE_DECIMAL_RLE : DE_INTEGER_RLE)
                               : (decimal ? DE_DECIMAL : DE_INTEGER);
            column->flags = has_value ? DE_HAS_ZONE : 0;
            column->raw_bytes = null_bytes + (plain_encoding(column->encoding)
                                ? rows * column->width : runs * (column->width + 4));
            if (column->raw_bytes > limit)
                ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                                errmsg("DUGRES segment exceeds dugres.segment_write_mb")));
            raw = palloc0(column->raw_bytes);
            memcpy(raw, bitmap, null_bytes);
            if (plain_encoding(column->encoding))
                for (row = 0; row < rows; ++row)
                    put_le(raw + null_bytes + row * column->width, (uint64) values[row], column->width);
            else
            {
                uint32 start = 0;
                uint32 position = null_bytes;

                while (start < rows)
                {
                    uint32 end = start + 1;

                    while (end < rows && values[end] == values[start])
                        ++end;
                    put_le(raw + position, end - start, 4);
                    put_le(raw + position + 4, (uint64) values[start], column->width);
                    position += 4 + column->width;
                    start = end;
                }
            }
            pfree(values);
            pfree(bitmap);
            return raw;
        }
        pfree(values);
        pfree(bitmap);
        column->minimum = column->maximum = 0;
    }
    {
        Oid send_function;
        bool is_varlena;
        StringInfoData payload;
        char *bitmap = palloc0(null_bytes);
        uint32 *offsets = palloc0(sizeof(uint32) * (rows + 1));
        uint64 overhead = (uint64) null_bytes + (rows + 1) * 4;
        uint64 payload_limit;

        if (overhead > limit)
            ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                            errmsg("DUGRES segment exceeds dugres.segment_write_mb")));
        payload_limit = limit - overhead;
        getTypeBinaryOutputInfo(attribute->atttypid, &send_function, &is_varlena);
        initStringInfo(&payload);
        for (row = 0; row < rows; ++row)
        {
            Datum datum;
            bool is_null;

            datum = slot_getattr(slots[row], column_number + 1, &is_null);
            if (is_null)
                bitmap[row / 8] |= 1U << (row % 8);
            else
            {
                struct varlena *detoasted = NULL;
                bytea *binary;
                Size bytes;

                /* A send function must never persist an external TOAST pointer. */
                if (is_varlena)
                {
                    detoasted = PG_DETOAST_DATUM(datum);
                    binary = OidSendFunctionCall(send_function, PointerGetDatum(detoasted));
                }
                else
                    binary = OidSendFunctionCall(send_function, datum);
                bytes = VARSIZE_ANY_EXHDR(binary);

                if (bytes > payload_limit || (uint64) payload.len > payload_limit - bytes)
                    ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                                    errmsg("DUGRES column exceeds dugres.segment_write_mb"),
                                    errhint("Reduce the input value size or increase the configured write budget.")));
                appendBinaryStringInfo(&payload, VARDATA_ANY(binary), (int) bytes);
                pfree(binary);
                if (detoasted != NULL && detoasted != (struct varlena *) DatumGetPointer(datum))
                    pfree(detoasted);
            }
            offsets[row + 1] = payload.len;
        }
        column->offset_bytes = (rows + 1) * 4;
        if ((uint64) null_bytes + column->offset_bytes + payload.len > limit)
            ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                            errmsg("DUGRES segment exceeds dugres.segment_write_mb")));
        column->raw_bytes = null_bytes + column->offset_bytes + payload.len;
        raw = palloc(column->raw_bytes);
        memcpy(raw, bitmap, null_bytes);
        for (row = 0; row <= rows; ++row)
            put_le(raw + null_bytes + row * 4, offsets[row], 4);
        memcpy(raw + null_bytes + column->offset_bytes, payload.data, payload.len);
        pfree(payload.data);
        pfree(bitmap);
        pfree(offsets);
    }
    return raw;
}

static void
write_column_header(char *header, const DeColumn *column)
{
    put_le(header, column->type, 4);
    put_le(header + 4, (uint32) column->typmod, 4);
    put_le(header + 8, column->flags, 4);
    header[12] = column->encoding;
    header[13] = column->width;
    header[14] = column->compression;
    put_le(header + 16, column->null_bytes, 4);
    put_le(header + 20, column->offset_bytes, 4);
    put_le(header + 24, column->raw_bytes, 4);
    put_le(header + 28, column->stored_bytes, 4);
    put_le(header + 32, column->data_offset, 8);
    put_le(header + 40, (uint64) column->minimum, 8);
    put_le(header + 48, (uint64) column->maximum, 8);
}

static bytea *
encode_segment(Relation relation, TupleTableSlot **slots, uint32 rows, const char *id)
{
    TupleDesc descriptor = RelationGetDescr(relation);
    uint32 columns = descriptor->natts;
    DeColumn *column = palloc0(sizeof(DeColumn) * columns);
    StringInfoData body;
    uint64 total_raw = columns * DE_COLUMN_HEADER;
    uint32 col;
    uint32 row;
    bytea *result;
    char *header;
    bool encrypt = segment_key_file != NULL && segment_key_file[0] != '\0';
    uint64 write_limit = (uint64) segment_write_mb * 1024U * 1024U;

    if (rows == 0 || rows > (uint32) segment_max_rows || columns == 0 || columns > MaxHeapAttributeNumber)
        ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED), errmsg("DUGRES segment shape exceeds supported bounds")));
    if (total_raw > write_limit)
        ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                        errmsg("DUGRES segment directory exceeds dugres.segment_write_mb")));
    for (row = 0; row < rows; ++row)
    {
        TupleDesc input;

        if (slots[row] == NULL || slots[row]->tts_tupleDescriptor == NULL)
            ereport(ERROR, (errmsg("DUGRES input slot must have a tuple descriptor")));
        input = slots[row]->tts_tupleDescriptor;
        if (input->natts != descriptor->natts)
            ereport(ERROR, (errmsg("DUGRES input slot schema does not match its relation")));
        for (col = 0; col < columns; ++col)
        {
            Form_pg_attribute expected = TupleDescAttr(descriptor, col);
            Form_pg_attribute actual = TupleDescAttr(input, col);

            if (expected->attisdropped != actual->attisdropped ||
                (!expected->attisdropped &&
                 (expected->atttypid != actual->atttypid || expected->atttypmod != actual->atttypmod)))
                ereport(ERROR, (errmsg("DUGRES input slot column %u does not match its relation", col + 1)));
        }
        slot_getallattrs(slots[row]);
    }
    initStringInfo(&body);
    enlargeStringInfo(&body, columns * DE_COLUMN_HEADER);
    memset(body.data, 0, columns * DE_COLUMN_HEADER);
    body.len = columns * DE_COLUMN_HEADER;
    body.data[body.len] = '\0';
    for (col = 0; col < columns; ++col)
    {
        char *raw = column_raw(descriptor, slots, rows, col, &column[col], write_limit - total_raw);
        Size bound = ZSTD_compressBound(column[col].raw_bytes);
        char *compressed = palloc(bound);
        Size compressed_bytes = ZSTD_compress(compressed, bound, raw,
                                              column[col].raw_bytes, segment_compression_level);
        bool compress = !ZSTD_isError(compressed_bytes) && compressed_bytes < column[col].raw_bytes;

        CHECK_FOR_INTERRUPTS();
        total_raw += column[col].raw_bytes;
        if (total_raw > write_limit)
            ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                            errmsg("DUGRES segment exceeds dugres.segment_write_mb uncompressed")));
        column[col].compression = compress ? DE_ZSTD : 0;
        column[col].stored_bytes = compress ? compressed_bytes : column[col].raw_bytes;
        column[col].data_offset = body.len;
        if ((uint64) body.len + column[col].stored_bytes + DE_HEADER > write_limit)
            ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                            errmsg("DUGRES segment exceeds dugres.segment_write_mb stored")));
        appendBinaryStringInfo(&body, compress ? compressed : raw, column[col].stored_bytes);
        write_column_header(body.data + col * DE_COLUMN_HEADER, &column[col]);
        pfree(compressed);
        pfree(raw);
    }
    result = palloc0(VARHDRSZ + DE_HEADER + body.len);
    SET_VARSIZE(result, VARHDRSZ + DE_HEADER + body.len);
    header = VARDATA(result);
    memcpy(header, "DUGCOL01", 8);
    put_le(header + 8, 1, 4);
    put_le(header + 12, DE_HEADER, 4);
    put_le(header + 16, rows, 4);
    put_le(header + 20, columns, 4);
    put_le(header + 24, columns * DE_COLUMN_HEADER, 4);
    put_le(header + 28, encrypt ? DE_ENCRYPTED : 0, 4);
    put_le(header + 32, total_raw, 8);
    put_le(header + 40, body.len, 8);
    put_le(header + 84, PG_VERSION_NUM / 10000, 4);
    put_le(header + 88, GetDatabaseEncoding(), 4);
    header[92] = sizeof(Datum);
    header[93] = storage_byte_order();
    header[94] = sizeof(void *);
    put_id(header + 96, id);
    memcpy(header + DE_HEADER, body.data, body.len);
    if (encrypt)
    {
        if (!pg_strong_random(header + 56, 12))
            ereport(ERROR, (errmsg("could not generate DUGRES segment encryption nonce")));
        crypt_body(header, header + DE_HEADER, body.len, true);
    }
    put_le(header + 48, segment_crc(header, DE_HEADER + body.len), 4);
    pfree(body.data);
    pfree(column);
    return result;
}

static void
reserve_decoded_bytes(uint64 *used, uint64 bytes, uint64 limit)
{
    if (*used > limit || bytes > limit - *used)
        ereport(ERROR, (errcode(ERRCODE_PROGRAM_LIMIT_EXCEEDED),
                        errmsg("DUGRES segment exceeds dugres.segment_decode_mb"),
                        errdetail("The budget includes column buffers, expanded RLE arrays and decoder metadata."),
                        errhint("Increase the decode budget to read this valid segment; lowering it does not change the stored data.")));
    *used += bytes;
}

static DeDecoded *
decode_segment(bytea *anchor, const char *id)
{
    Size length = VARSIZE_ANY_EXHDR(anchor);
    char *data = VARDATA_ANY(anchor);
    char *body;
    uint64 expected_raw;
    uint64 actual_raw;
    uint64 expected_offset;
    uint64 stored_length;
    uint64 decoded_bytes = sizeof(DeDecoded);
    uint64 decode_limit = (uint64) segment_decode_mb * 1024U * 1024U;
    DeDecoded *result;
    uint32 col;
    uint32 i;

    de_check(length >= DE_HEADER && length <= DE_MAX_BYTES, "invalid envelope length");
    de_check(memcmp(data, "DUGCOL01", 8) == 0 && get_le(data + 8, 4) == 1 &&
             get_le(data + 12, 4) == DE_HEADER, "unsupported file format");
    de_check(get_le(data + 48, 4) == segment_crc(data, length), "CRC32C checksum mismatch");
    result = palloc0(sizeof(DeDecoded));
    if (id != NULL)
        strlcpy(result->id, id, sizeof(result->id));
    result->rows = get_le(data + 16, 4);
    result->columns = get_le(data + 20, 4);
    result->flags = get_le(data + 28, 4);
    de_check(result->rows > 0 && result->rows <= DE_MAX_ROWS && result->columns > 0 &&
             result->columns <= MaxHeapAttributeNumber, "invalid row or column count");
    de_check(get_le(data + 24, 4) == result->columns * DE_COLUMN_HEADER,
             "invalid column-directory length");
    de_check(result->flags <= DE_ENCRYPTED, "unsupported envelope flags");
    expected_raw = get_le(data + 32, 8);
    stored_length = get_le(data + 40, 8);
    de_check(expected_raw <= DE_MAX_BYTES && stored_length == length - DE_HEADER &&
             stored_length >= result->columns * DE_COLUMN_HEADER, "invalid body size");
    de_check(get_le(data + 52, 4) == 0, "nonzero reserved header field");
    de_check(get_le(data + 84, 4) == PG_VERSION_NUM / 10000 &&
             get_le(data + 88, 4) == (uint32) GetDatabaseEncoding() &&
             (unsigned char) data[92] == sizeof(Datum) &&
             (unsigned char) data[93] == storage_byte_order() &&
             (unsigned char) data[94] == sizeof(void *),
             "PostgreSQL major, database encoding, or producer ABI does not match");
    de_check(data[95] == 0, "nonzero reserved ABI byte");
    for (i = 112; i < DE_HEADER; ++i)
        de_check(data[i] == 0, "nonzero reserved header bytes");
    if (id != NULL)
    {
        char expected_id[16];

        put_id(expected_id, id);
        de_check(memcmp(expected_id, data + 96, sizeof(expected_id)) == 0,
                 "segment ID does not match its authenticated envelope");
    }
    if (!(result->flags & DE_ENCRYPTED))
        for (i = 56; i < 84; ++i)
            de_check(data[i] == 0, "unexpected encryption metadata");
    body = palloc(stored_length);
    memcpy(body, data + DE_HEADER, stored_length);
    if (result->flags & DE_ENCRYPTED)
    {
        char header[DE_HEADER];

        memcpy(header, data, DE_HEADER);
        crypt_body(header, body, stored_length, false);
    }
    reserve_decoded_bytes(&decoded_bytes, (uint64) sizeof(DeColumn) * result->columns, decode_limit);
    result->column = palloc0(sizeof(DeColumn) * result->columns);
    actual_raw = result->columns * DE_COLUMN_HEADER;
    expected_offset = result->columns * DE_COLUMN_HEADER;
    for (col = 0; col < result->columns; ++col)
    {
        const char *header = body + col * DE_COLUMN_HEADER;
        DeColumn *column = &result->column[col];
        uint32 row;
        bool has_zone = false;
        int64 minimum = 0;
        int64 maximum = 0;

        CHECK_FOR_INTERRUPTS();
        column->type = get_le(header, 4);
        column->typmod = (int32) get_le(header + 4, 4);
        column->flags = get_le(header + 8, 4);
        column->encoding = header[12];
        column->width = header[13];
        column->compression = header[14];
        column->null_bytes = get_le(header + 16, 4);
        column->offset_bytes = get_le(header + 20, 4);
        column->raw_bytes = get_le(header + 24, 4);
        column->stored_bytes = get_le(header + 28, 4);
        column->data_offset = get_le(header + 32, 8);
        column->minimum = get_signed(header + 40, 8);
        column->maximum = get_signed(header + 48, 8);
        de_check(header[15] == 0 && column->flags <= (DE_DROPPED | DE_HAS_ZONE) &&
                 column->encoding <= DE_DECIMAL_RLE && column->compression <= DE_ZSTD,
                 "unsupported column metadata");
        de_check(column->null_bytes == (result->rows + 7) / 8 &&
                 column->raw_bytes >= column->null_bytes && column->raw_bytes <= DE_MAX_BYTES &&
                 column->data_offset == expected_offset && expected_offset <= stored_length &&
                 column->stored_bytes <= stored_length - expected_offset, "invalid column block bounds");
        actual_raw += column->raw_bytes;
        de_check(actual_raw <= expected_raw, "uncompressed column size exceeds envelope size");
        expected_offset += column->stored_bytes;
        reserve_decoded_bytes(&decoded_bytes, column->raw_bytes, decode_limit);
        column->raw = palloc(column->raw_bytes);
        if (column->compression == DE_ZSTD)
        {
            Size decoded = ZSTD_decompress(column->raw, column->raw_bytes,
                                            body + column->data_offset, column->stored_bytes);

            de_check(!ZSTD_isError(decoded) && decoded == column->raw_bytes,
                     "invalid Zstandard column block");
        }
        else
        {
            de_check(column->stored_bytes == column->raw_bytes, "uncompressed column length mismatch");
            memcpy(column->raw, body + column->data_offset, column->raw_bytes);
        }
        if (result->rows % 8 != 0)
            de_check(((unsigned char) column->raw[column->null_bytes - 1] >> (result->rows % 8)) == 0,
                     "nonzero NULL bitmap padding");
        if (column->flags & DE_DROPPED)
        {
            de_check(column->flags == DE_DROPPED && column->encoding == DE_BINARY &&
                     column->width == 0 && column->offset_bytes == 0 &&
                     column->raw_bytes == column->null_bytes && column->minimum == 0 && column->maximum == 0,
                     "invalid dropped column metadata");
            for (row = 0; row < result->rows; ++row)
                de_check((column->raw[row / 8] & (1U << (row % 8))) != 0, "non-NULL dropped column");
            continue;
        }
        de_check(OidIsValid(column->type), "invalid column type");
        if (column->encoding == DE_BINARY)
        {
            uint32 payload_bytes;
            uint32 previous = 0;

            /* Prior writers used binary send/receive for DATE. Keep that
             * layout readable while new DATE blocks use signed epoch days. */
            de_check(!integer_type(column->type) && column->flags == 0 && column->width == 0 &&
                     column->minimum == 0 && column->maximum == 0 &&
                     column->offset_bytes == (result->rows + 1) * 4 &&
                     (uint64) column->null_bytes + column->offset_bytes <= column->raw_bytes,
                     "invalid binary column layout");
            payload_bytes = column->raw_bytes - column->null_bytes - column->offset_bytes;
            de_check(get_le(column->raw + column->null_bytes, 4) == 0, "nonzero initial binary offset");
            for (row = 0; row < result->rows; ++row)
            {
                uint32 next = get_le(column->raw + column->null_bytes + (row + 1) * 4, 4);
                bool is_null = (column->raw[row / 8] & (1U << (row % 8))) != 0;

                de_check(next >= previous && next <= payload_bytes && (!is_null || next == previous),
                         "invalid binary column offsets");
                previous = next;
            }
            de_check(previous == payload_bytes, "trailing binary column bytes");
            getTypeBinaryInputInfo(column->type, &column->receive_function, &column->io_parameter);
        }
        else
        {
            int precision = 0;
            int scale = 0;
            bool decimal = decimal_encoding(column->encoding);

            de_check((decimal ? column->type == NUMERICOID &&
                      decimal_typmod(column->typmod, &precision, &scale)
                      : narrowed_type(column->type)) && column->offset_bytes == 0 &&
                     (column->width == 1 || column->width == 2 || column->width == 4 || column->width == 8),
                     "invalid narrowed integer layout");
            if (plain_encoding(column->encoding))
            {
                de_check(column->raw_bytes == column->null_bytes + result->rows * column->width,
                         "invalid narrowed integer payload size");
            }
            else
            {
                uint32 position = column->null_bytes;
                int64 previous = 0;

                reserve_decoded_bytes(&decoded_bytes, (uint64) sizeof(int64) * result->rows, decode_limit);
                column->integers = palloc(sizeof(int64) * result->rows);
                row = 0;
                while (position < column->raw_bytes)
                {
                    uint32 count;
                    int64 value;
                    uint32 item;

                    de_check(column->raw_bytes - position >= 4U + column->width, "truncated integer run");
                    count = get_le(column->raw + position, 4);
                    value = get_signed(column->raw + position + 4, column->width);
                    de_check(count > 0 && count <= result->rows - row && (row == 0 || value != previous),
                             "invalid integer run length");
                    for (item = 0; item < count; ++item)
                        column->integers[row++] = value;
                    previous = value;
                    position += 4 + column->width;
                }
                de_check(row == result->rows, "integer runs do not cover all rows");
            }
            for (row = 0; row < result->rows; ++row)
            {
                bool is_null = (column->raw[row / 8] & (1U << (row % 8))) != 0;
                int64 value = plain_encoding(column->encoding)
                              ? get_signed(column->raw + column->null_bytes + row * column->width, column->width)
                              : column->integers[row];

                if (is_null)
                    de_check(value == 0, "noncanonical integer NULL placeholder");
                else
                {
                    if (decimal)
                        de_check(value > -decimal_limit(precision) && value < decimal_limit(precision),
                                 "decimal coefficient exceeds declared precision");
                    if (column->type == INT2OID)
                        de_check(value >= INT16_MIN && value <= INT16_MAX, "smallint value out of bounds");
                    if (column->type == INT4OID)
                        de_check(value >= INT32_MIN && value <= INT32_MAX, "integer value out of bounds");
                    if (column->type == DATEOID)
                        de_check(value >= INT32_MIN && value <= INT32_MAX &&
                                 (DATE_NOT_FINITE((DateADT) value) || IS_VALID_DATE((DateADT) value)),
                                 "date value out of bounds");
                    if (!has_zone)
                        minimum = maximum = value;
                    else
                    {
                        minimum = Min(minimum, value);
                        maximum = Max(maximum, value);
                    }
                    has_zone = true;
                }
            }
            de_check(column->flags == (has_zone ? DE_HAS_ZONE : 0) &&
                     column->minimum == minimum && column->maximum == maximum &&
                     column->width == (has_zone ? integer_width(minimum, maximum) : 1),
                     "integer zone map does not match column values");
        }
    }
    de_check(actual_raw == expected_raw && expected_offset == stored_length,
             "column blocks do not cover the segment body");
    result->bytes = expected_raw;
    pfree(body);
    return result;
}

void
de_segment_cache_reset(void)
{
    uint32 i;

    ++segment_cache_generation;
    segment_cache_recent = NULL;
    segment_cache_available = NULL;
    segment_cache_bytes = 0;
    for (i = 0; i < DE_CACHE_SLOTS; ++i)
    {
        if (segment_cache_slots[i].context != NULL)
            MemoryContextDelete(segment_cache_slots[i].context);
        memset(&segment_cache_slots[i], 0, sizeof(DeCacheSlot));
    }
}

static DeCacheSlot *
cache_find(const char *id)
{
    uint32 i;

    if (segment_cache_recent != NULL &&
        strcmp(segment_cache_recent->segment->id, id) == 0)
        return segment_cache_recent;
    for (i = 0; i < DE_CACHE_SLOTS; ++i)
        if (segment_cache_slots[i].segment != NULL &&
            strcmp(segment_cache_slots[i].segment->id, id) == 0)
            return &segment_cache_slots[i];
    return NULL;
}

/* Remove the slot before executing any type callback. Its independent context
 * is then owned by the row context and survives nested reads or a GUC reset. */
static MemoryContext
cache_take(DeCacheSlot *slot, MemoryContext owner)
{
    MemoryContext context = slot->context;

    MemoryContextSetParent(context, owner);
    segment_cache_bytes -= slot->bytes;
    if (segment_cache_recent == slot)
        segment_cache_recent = NULL;
    memset(slot, 0, sizeof(*slot));
    segment_cache_available = slot;
    return context;
}

static void
cache_retain(DeDecoded *segment, MemoryContext context, bool check_existing)
{
    uint64 limit = (uint64) segment_cache_mb * 1024U * 1024U;
    Size bytes = MemoryContextMemAllocated(context, true);
    DeCacheSlot *available;

    if (bytes > limit || (check_existing && cache_find(segment->id) != NULL))
        return;
    /* The counter is only an ordering token; restart it safely on wraparound. */
    if (segment_cache_clock == UINT64_MAX)
    {
        de_segment_cache_reset();
        segment_cache_clock = 0;
    }
    for (;;)
    {
        DeCacheSlot *oldest = NULL;
        uint32 i;

        available = segment_cache_available;
        if (available != NULL && available->context == NULL &&
            segment_cache_bytes + bytes <= limit)
            break;
        available = NULL;
        for (i = 0; i < DE_CACHE_SLOTS; ++i)
        {
            DeCacheSlot *slot = &segment_cache_slots[i];

            if (slot->context == NULL)
                available = slot;
            else if (oldest == NULL || slot->used < oldest->used)
                oldest = slot;
        }
        if (available != NULL && segment_cache_bytes + bytes <= limit)
            break;
        Assert(oldest != NULL);
        segment_cache_bytes -= oldest->bytes;
        if (segment_cache_recent == oldest)
            segment_cache_recent = NULL;
        MemoryContextDelete(oldest->context);
        memset(oldest, 0, sizeof(*oldest));
    }
    MemoryContextSetParent(context, TopMemoryContext);
    available->segment = segment;
    available->context = context;
    available->bytes = bytes;
    available->used = ++segment_cache_clock;
    segment_cache_bytes += bytes;
    segment_cache_recent = available;
    segment_cache_available = NULL;
}

static void
assign_segment_key(const char *newval, void *extra)
{
    de_segment_cache_reset();
}

static void
assign_cache_limit(int newval, void *extra)
{
    de_segment_cache_reset();
}

void
de_storage_init(void)
{
    DefineCustomStringVariable("dugres.archive_dir", "Immutable segment archive directory.", NULL,
                               &archive_directory, "", PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomStringVariable("dugres.segment_key_file", "Private 32-byte AES-256-GCM segment key.", NULL,
                               &segment_key_file, "", PGC_SUSET, 0, NULL, assign_segment_key, NULL);
    DefineCustomIntVariable("dugres.segment_cache_mb", "Maximum retained decoded segment cache in megabytes.", NULL,
                            &segment_cache_mb, 64, 1, 256, PGC_SUSET, GUC_UNIT_MB, NULL, assign_cache_limit, NULL);
    DefineCustomIntVariable("dugres.segment_compression_level", "Zstandard column compression level.", NULL,
                            &segment_compression_level, 3, 1, 19, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("dugres.segment_max_rows", "Maximum rows in a newly sealed segment.", NULL,
                            &segment_max_rows, DE_MAX_ROWS, 1, DE_MAX_ROWS, PGC_SUSET, 0, NULL, NULL, NULL);
    DefineCustomIntVariable("dugres.segment_write_mb", "Maximum stored envelope and raw body size for new segments in megabytes.", NULL,
                            &segment_write_mb, 64, 1, 64, PGC_SUSET, GUC_UNIT_MB, NULL, NULL, NULL);
    DefineCustomIntVariable("dugres.segment_decode_mb", "Maximum decoded segment buffers including expanded RLE arrays in megabytes.", NULL,
                            &segment_decode_mb, 64, 1, 1024, PGC_SUSET, GUC_UNIT_MB, NULL, assign_cache_limit, NULL);
}

uint32
de_segment_write_row_limit(void)
{
    return (uint32) segment_max_rows;
}

uint64
de_segment_write_byte_limit(void)
{
    return (uint64) segment_write_mb * 1024U * 1024U;
}

uint64
de_segment_cached_builtin_rows(void)
{
    return cached_builtin_rows;
}

uint64
de_segment_context_rows(void)
{
    return context_rows;
}

void
de_segment_encode_pending(Relation relation, TupleTableSlot *slot, DeSegmentRef *result)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext temporary = AllocSetContextCreate(caller, "DUGRES pending row encoding",
                                                     ALLOCSET_DEFAULT_SIZES);
    bytea *encoded;

    MemoryContextSwitchTo(temporary);
    new_id(result->id);
    encoded = encode_segment(relation, &slot, 1, result->id);
    MemoryContextSwitchTo(caller);
    result->anchor = DatumGetByteaPCopy(PointerGetDatum(encoded));
    result->rows = 1;
    MemoryContextDelete(temporary);
}

void
de_segment_seal(Relation relation, TupleTableSlot **slots, uint32 rows, DeSegmentRef *result)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext temporary = AllocSetContextCreate(caller, "DUGRES segment seal", ALLOCSET_DEFAULT_SIZES);
    bytea *encoded;
    char *directory;
    char *archive;

    MemoryContextSwitchTo(temporary);
    new_id(result->id);
    encoded = encode_segment(relation, slots, rows, result->id);
    directory = directory_path(false);
    archive = directory_path(true);
    (void) install_bytes(directory, result->id, encoded);
    (void) install_bytes(archive, result->id, encoded);
    MemoryContextSwitchTo(caller);
    result->anchor = DatumGetByteaPCopy(PointerGetDatum(encoded));
    result->rows = rows;
    MemoryContextDelete(temporary);
}

void
de_segment_validate_anchor(bytea *anchor)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext temporary = AllocSetContextCreate(caller, "DUGRES segment validation", ALLOCSET_DEFAULT_SIZES);

    MemoryContextSwitchTo(temporary);
    (void) decode_segment(anchor, NULL);
    MemoryContextSwitchTo(caller);
    MemoryContextDelete(temporary);
}

void
de_segment_restore(const char *id, bytea *anchor)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext temporary;
    char *directory;

    check_id(id);
    temporary = AllocSetContextCreate(caller, "DUGRES restore validation", ALLOCSET_DEFAULT_SIZES);
    MemoryContextSwitchTo(temporary);
    (void) decode_segment(anchor, id);
    directory = directory_path(false);
    (void) install_bytes(directory, id, anchor);
    MemoryContextSwitchTo(caller);
    MemoryContextDelete(temporary);
}

/* A damaged local copy may be repaired from either independently validated
 * durable copy.  Only corruption is recoverable here: permission, key setup,
 * cancellation and allocation failures must retain their original errors.
 */
static DeDecoded *
read_candidate(const char *path, const char *id, bytea **anchor,
               bool *damaged, ErrorData **corruption)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext candidate = AllocSetContextCreate(caller, "DUGRES recovery candidate", ALLOCSET_DEFAULT_SIZES);
    DeDecoded *result = NULL;

    *anchor = NULL;
    *damaged = false;
    PG_TRY();
    {
        MemoryContextSwitchTo(candidate);
        *anchor = read_path(path, true);
        if (*anchor != NULL)
            result = decode_segment(*anchor, id);
        MemoryContextSwitchTo(caller);
    }
    PG_CATCH();
    {
        ErrorData *error;

        MemoryContextSwitchTo(caller);
        error = CopyErrorData();
        FlushErrorState();
        MemoryContextDelete(candidate);
        if (error->sqlerrcode != ERRCODE_DATA_CORRUPTED)
            ReThrowError(error);
        if (*corruption != NULL)
            FreeErrorData(*corruption);
        *corruption = error;
        *anchor = NULL;
        *damaged = true;
        result = NULL;
    }
    PG_END_TRY();
    if (result == NULL && !*damaged)
        MemoryContextDelete(candidate);
    return result;
}

static void
quarantine_copy(const char *directory, const char *id)
{
    char suffix[33];
    char *path = psprintf("%s/%s.dcol", directory, id);
    char *quarantine;

    new_id(suffix);
    quarantine = psprintf("%s/.%s.corrupt.%s", directory, id, suffix);
    if (rename(path, quarantine) < 0 && errno != ENOENT)
        ereport(ERROR, (errcode_for_file_access(), errmsg("could not quarantine corrupt DUGRES segment: %m")));
    fsync_fname(directory, true);
    pfree(path);
    pfree(quarantine);
}

static DeDecoded *
load_segment(Relation relation, const char *id)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext context;
    DeCacheSlot *cached;
    DeDecoded *result = NULL;

    check_id(id);
    cached = cache_find(id);
    if (cached != NULL)
        return cached->segment;
    context = AllocSetContextCreate(caller, "DUGRES decoded segment cache", ALLOCSET_DEFAULT_SIZES);
    PG_TRY();
    {
        char *directory;
        char *path;
        bytea *anchor;
        bool local_damaged;
        ErrorData *corruption = NULL;

        MemoryContextSwitchTo(context);
        directory = directory_path(false);
        path = psprintf("%s/%s.dcol", directory, id);
        result = read_candidate(path, id, &anchor, &local_damaged, &corruption);
        if (result == NULL)
        {
            char *archive = directory_path(true);
            char *archive_path = psprintf("%s/%s.dcol", archive, id);
            bool archive_damaged;
            bool from_catalog = false;

            result = read_candidate(archive_path, id, &anchor, &archive_damaged, &corruption);
            if (result == NULL)
            {
                anchor = de_segment_lookup_anchor(relation, id);
                if (anchor == NULL && corruption != NULL)
                    ReThrowError(corruption);
                de_check(anchor != NULL, "missing file, archive copy, and transactional WAL anchor");
                result = decode_segment(anchor, id);
                from_catalog = true;
            }
            if (local_damaged)
                quarantine_copy(directory, id);
            (void) install_bytes(directory, id, anchor);
            if (from_catalog)
            {
                if (archive_damaged)
                    quarantine_copy(archive, id);
                (void) install_bytes(archive, id, anchor);
            }
            ereport(LOG, (errmsg("recovered DUGRES segment \"%s\" from %s", id,
                                 from_catalog ? "transactional WAL anchor" : "archive")));
            pfree(archive_path);
            pfree(archive);
        }
        if (corruption != NULL)
            FreeErrorData(corruption);
        pfree(anchor);
        pfree(path);
        pfree(directory);
        MemoryContextSwitchTo(caller);
    }
    PG_CATCH();
    {
        MemoryContextSwitchTo(caller);
        MemoryContextDelete(context);
        PG_RE_THROW();
    }
    PG_END_TRY();
    /* Large segments remain readable without retaining an oversized cache.
     * The caller's per-row context owns them and frees them after materializing
     * the row.  Include allocator overhead and expanded RLE values in the cap.
     */
    cache_retain(result, context, false);
    return result;
}

/* Cached integer/DATE rows need no receive functions, domain checks or other
 * reentrant type callbacks. Keep their small Datum/null arrays on the stack
 * and form the owned heap tuple directly. Cold reads, wider descriptors and
 * other types retain the generic row context and cache-pin ownership rules. */
static void check_segment_schema(Relation relation, DeDecoded *segment, uint32 row);

/* Pending anchors are authoritative heap/TOAST WAL data. Decoding them must
 * not hydrate an external file per row: only the bounded batch sealer writes
 * files. The immutable UUID/value pair shares the existing byte-bounded cache
 * and generation-safe pinning rules with ordinary sealed segments. */
static DeDecoded *
load_pending_anchor(bytea *anchor, const char *id)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext context;
    DeDecoded *result;
    DeCacheSlot *cached = cache_find(id);

    if (cached != NULL)
        return cached->segment;

    context = AllocSetContextCreate(caller, "DUGRES pending anchor cache",
                                    ALLOCSET_DEFAULT_SIZES);
    PG_TRY();
    {
        MemoryContextSwitchTo(context);
        result = decode_segment(anchor, id);
        MemoryContextSwitchTo(caller);
    }
    PG_CATCH();
    {
        MemoryContextSwitchTo(caller);
        MemoryContextDelete(context);
        PG_RE_THROW();
    }
    PG_END_TRY();
    cache_retain(result, context, false);
    return result;
}

static bool
materialize_cached_builtin(Relation relation, DeCacheSlot *cached,
                           uint32 row, TupleTableSlot *slot,
                           bool projected, const Bitmapset *attributes)
{
    DeDecoded *segment = cached->segment;
    TupleDesc descriptor = RelationGetDescr(relation);
    Datum values[DE_CACHED_BUILTIN_COLUMNS];
    bool nulls[DE_CACHED_BUILTIN_COLUMNS];
    MemoryContext caller;
    HeapTuple tuple;
    uint32 col;

    if ((uint32) descriptor->natts > DE_CACHED_BUILTIN_COLUMNS)
        return false;
    de_check(row < segment->rows, "row index outside segment bounds");
    de_check(segment->columns <= (uint32) descriptor->natts, "segment schema has more columns than the relation");
    for (col = 0; col < (uint32) descriptor->natts; ++col)
    {
        Form_pg_attribute attribute = TupleDescAttr(descriptor, col);
        DeColumn *column;
        int64 value;

        values[col] = (Datum) 0;
        nulls[col] = true;
        if (attribute->attisdropped)
            continue;
        if (projected && !bms_is_member(col, attributes))
            continue;
        if (!attribute->attbyval || !narrowed_type(attribute->atttypid))
            return false;
        if (col >= segment->columns)
        {
            values[col] = getmissingattr(descriptor, col + 1, &nulls[col]);
            continue;
        }
        column = &segment->column[col];
        if ((column->flags & DE_DROPPED) || column->type != attribute->atttypid ||
            (column->encoding != DE_INTEGER && column->encoding != DE_INTEGER_RLE))
            return false;
        nulls[col] = (column->raw[row / 8] & (1U << (row % 8))) != 0;
        if (nulls[col])
            continue;
        value = column->encoding == DE_INTEGER
                ? get_signed(column->raw + column->null_bytes + row * column->width, column->width)
                : column->integers[row];
        values[col] = attribute->atttypid == INT2OID ? Int16GetDatum((int16) value) :
                      attribute->atttypid == INT4OID ? Int32GetDatum((int32) value) :
                      attribute->atttypid == DATEOID ? DateADTGetDatum((DateADT) value) : Int64GetDatum(value);
    }
    ExecClearTuple(slot);
    caller = MemoryContextSwitchTo(slot->tts_mcxt);
    tuple = heap_form_tuple(descriptor, values, nulls);
    MemoryContextSwitchTo(caller);
    ExecForceStoreHeapTuple(tuple, slot, true);
    /* Touch LRU ordering even though this path does not detach/reinsert an
     * entry. Reset only after tuple ownership no longer depends on its bytes. */
    if (segment_cache_clock == UINT64_MAX)
    {
        de_segment_cache_reset();
        segment_cache_clock = 0;
    }
    else
    {
        cached->used = ++segment_cache_clock;
        segment_cache_recent = cached;
    }
    ++cached_builtin_rows;
    return true;
}

static void
read_tuple(Relation relation, const char *id, uint32 row, TupleTableSlot *slot,
           bool projected, const Bitmapset *attributes, bytea *anchor)
{
    DeDecoded *segment;
    TupleDesc descriptor = RelationGetDescr(relation);
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext temporary;
    MemoryContext active_cache = NULL;
    DeCacheSlot *cached;
    uint64 generation;
    uint64 pinned_clock;
    Datum *values;
    bool *nulls;
    HeapTuple tuple;
    uint32 col;

    check_id(id);
    cached = cache_find(id);
    if (anchor != NULL && cached != NULL)
        check_segment_schema(relation, cached->segment, row);
    if (cached != NULL && materialize_cached_builtin(relation, cached, row, slot,
                                                     projected, attributes))
        return;
    temporary = AllocSetContextCreate(caller, "DUGRES logical row", ALLOCSET_SMALL_SIZES);
    MemoryContextSwitchTo(temporary);
    segment = anchor != NULL ? load_pending_anchor(anchor, id) : load_segment(relation, id);
    if (anchor != NULL)
        check_segment_schema(relation, segment, row);
    generation = segment_cache_generation;
    pinned_clock = segment_cache_clock;
    cached = cache_find(id);
    if (cached != NULL && cached->segment == segment)
    {
        /* Type receive/domain constraint functions can execute nested SQL or
         * change GUCs.  Pin this segment by taking it out of the global cache;
         * nested reads may safely populate a different cache.  Errors then
         * release our pinned segment with the ordinary per-row context.
         */
        active_cache = cache_take(cached, temporary);
    }
    de_check(row < segment->rows, "row index outside segment bounds");
    de_check(segment->columns <= (uint32) descriptor->natts, "segment schema has more columns than the relation");
    values = palloc0(sizeof(Datum) * descriptor->natts);
    nulls = palloc0(sizeof(bool) * descriptor->natts);
    for (col = 0; col < (uint32) descriptor->natts; ++col)
    {
        Form_pg_attribute attribute = TupleDescAttr(descriptor, col);
        DeColumn *column;

        if (attribute->attisdropped || (projected && !bms_is_member(col, attributes)))
        {
            nulls[col] = true;
            continue;
        }
        if (col >= segment->columns)
        {
            values[col] = getmissingattr(descriptor, col + 1, &nulls[col]);
            continue;
        }
        column = &segment->column[col];
        de_check(!(column->flags & DE_DROPPED) && column->type == attribute->atttypid &&
                 (!decimal_encoding(column->encoding) || column->typmod == attribute->atttypmod),
                 "stored column type does not match relation schema");
        nulls[col] = (column->raw[row / 8] & (1U << (row % 8))) != 0;
        if (nulls[col])
            continue;
        if (column->encoding != DE_BINARY)
        {
            int64 value = plain_encoding(column->encoding)
                          ? get_signed(column->raw + column->null_bytes + row * column->width, column->width)
                          : column->integers[row];

            values[col] = decimal_encoding(column->encoding) ? decimal_datum(value, column->typmod) :
                          attribute->atttypid == INT2OID ? Int16GetDatum((int16) value) :
                          attribute->atttypid == INT4OID ? Int32GetDatum((int32) value) :
                          attribute->atttypid == DATEOID ? DateADTGetDatum((DateADT) value) : Int64GetDatum(value);
        }
        else
        {
            uint32 begin = get_le(column->raw + column->null_bytes + row * 4, 4);
            uint32 end = get_le(column->raw + column->null_bytes + (row + 1) * 4, 4);
            StringInfoData input;

            input.data = palloc(end - begin + 1);
            memcpy(input.data, column->raw + column->null_bytes + column->offset_bytes + begin, end - begin);
            input.data[end - begin] = '\0';
            input.len = end - begin;
            input.maxlen = input.len + 1;
            input.cursor = 0;
            values[col] = OidReceiveFunctionCall(column->receive_function, &input,
                                                 column->io_parameter, column->typmod);
            de_check(input.cursor == input.len, "type receive function left unread binary column bytes");
        }
    }
    ExecClearTuple(slot);
    MemoryContextSwitchTo(slot->tts_mcxt);
    tuple = heap_form_tuple(descriptor, values, nulls);
    MemoryContextSwitchTo(caller);
    ExecForceStoreHeapTuple(tuple, slot, true);
    if (active_cache != NULL && generation == segment_cache_generation)
        cache_retain(segment, active_cache, segment_cache_clock != pinned_clock);
    MemoryContextDelete(temporary);
    ++context_rows;
}

void
de_segment_read_tuple(Relation relation, const char *id, uint32 row, TupleTableSlot *slot)
{
    read_tuple(relation, id, row, slot, false, NULL, NULL);
}

void
de_segment_read_tuple_projected(Relation relation, const char *id, uint32 row,
                                const Bitmapset *attributes, TupleTableSlot *slot)
{
    read_tuple(relation, id, row, slot, true, attributes, NULL);
}

void
de_segment_read_anchor(Relation relation, const char *id, bytea *anchor,
                       uint32 row, bool projected, const Bitmapset *attributes,
                       TupleTableSlot *slot)
{
    if (anchor == NULL)
        ereport(ERROR, (errcode(ERRCODE_DATA_CORRUPTED),
                        errmsg("DUGRES pending row anchor is NULL")));
    read_tuple(relation, id, row, slot, projected, attributes, anchor);
}

uint64
de_segment_cache_epoch(void)
{
    return segment_cache_generation;
}

static void
check_segment_schema(Relation relation, DeDecoded *segment, uint32 row)
{
    TupleDesc descriptor = RelationGetDescr(relation);
    uint32 col;

    de_check(row < segment->rows, "row index outside segment bounds");
    de_check(segment->columns <= (uint32) descriptor->natts,
             "segment schema has more columns than the relation");
    for (col = 0; col < segment->columns; ++col)
    {
        Form_pg_attribute attribute = TupleDescAttr(descriptor, col);
        DeColumn *column = &segment->column[col];

        if (attribute->attisdropped)
            continue;
        de_check(!(column->flags & DE_DROPPED) && column->type == attribute->atttypid &&
                 (!decimal_encoding(column->encoding) || column->typmod == attribute->atttypmod),
                 "stored column type does not match relation schema");
    }
}

static bool
zone_clause_may_match(Relation relation, DeDecoded *segment, const DeZoneClause *clause)
{
    TupleDesc descriptor = RelationGetDescr(relation);
    Form_pg_attribute attribute;
    int64 minimum = 0;
    int64 maximum = 0;
    bool has_value;
    bool has_null = false;

    de_check(clause->attribute > 0 && clause->attribute <= descriptor->natts,
             "zone attribute outside relation schema");
    attribute = TupleDescAttr(descriptor, clause->attribute - 1);
    de_check(!attribute->attisdropped && attribute->atttypid == clause->type &&
             integer_type(clause->type), "zone attribute type does not match relation schema");
    if ((uint32) clause->attribute > segment->columns)
    {
        Datum value = getmissingattr(descriptor, clause->attribute, &has_null);

        has_value = !has_null;
        if (has_value)
            minimum = maximum = clause->type == INT2OID ? DatumGetInt16(value) :
                                clause->type == INT4OID ? DatumGetInt32(value) : DatumGetInt64(value);
    }
    else
    {
        DeColumn *column = &segment->column[clause->attribute - 1];

        /* decode_segment recomputed these bounds and validated the NULL
         * bitmap against its actual payload before this proof is permitted. */
        has_value = (column->flags & DE_HAS_ZONE) != 0;
        minimum = column->minimum;
        maximum = column->maximum;
        if (clause->operation == DE_ZONE_IS_NULL)
        {
            uint32 byte;

            for (byte = 0; byte < column->null_bytes; ++byte)
                if (column->raw[byte] != 0)
                {
                    has_null = true;
                    break;
                }
        }
    }
    if (clause->operation == DE_ZONE_IS_NULL)
        return has_null;
    if (clause->operation == DE_ZONE_IS_NOT_NULL)
        return has_value;
    if (!has_value || clause->constant_is_null)
        return false;
    switch (clause->operation)
    {
        case DE_ZONE_EQUAL:
            return clause->constant >= minimum && clause->constant <= maximum;
        case DE_ZONE_NOT_EQUAL:
            return minimum != maximum || minimum != clause->constant;
        case DE_ZONE_LESS:
            return minimum < clause->constant;
        case DE_ZONE_LESS_EQUAL:
            return minimum <= clause->constant;
        case DE_ZONE_GREATER:
            return maximum > clause->constant;
        case DE_ZONE_GREATER_EQUAL:
            return maximum >= clause->constant;
        default:
            elog(ERROR, "invalid DUGRES zone comparison");
    }
    return true;
}

bool
de_segment_zone_check(Relation relation, const char *id, uint32 row,
                      const DeZoneClause *clauses, int count,
                      uint32 *rows, uint64 *epoch)
{
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext temporary = AllocSetContextCreate(caller, "DUGRES scan zone proof",
                                                     ALLOCSET_SMALL_SIZES);
    DeDecoded *segment;
    bool matches = true;
    int i;

    MemoryContextSwitchTo(temporary);
    segment = load_segment(relation, id);
    check_segment_schema(relation, segment, row);
    *rows = segment->rows;
    *epoch = segment_cache_generation;
    for (i = 0; i < count; ++i)
        if (!zone_clause_may_match(relation, segment, &clauses[i]))
            matches = false;
    MemoryContextSwitchTo(caller);
    MemoryContextDelete(temporary);
    return matches;
}

Datum
dugres_segment_info(PG_FUNCTION_ARGS)
{
    bytea *anchor = PG_GETARG_BYTEA_PP(0);
    MemoryContext caller = CurrentMemoryContext;
    MemoryContext temporary = AllocSetContextCreate(caller, "DUGRES segment information", ALLOCSET_DEFAULT_SIZES);
    DeDecoded *segment;
    StringInfoData json;
    uint32 col;
    char *copy;
    Datum result;

    MemoryContextSwitchTo(temporary);
    segment = decode_segment(anchor, NULL);
    initStringInfo(&json);
    appendStringInfo(&json, "{\"version\":1,\"rows\":%u,\"columns\":%u,\"encrypted\":%s,\"raw_bytes\":%zu,\"column_blocks\":[",
                     segment->rows, segment->columns, (segment->flags & DE_ENCRYPTED) ? "true" : "false", segment->bytes);
    for (col = 0; col < segment->columns; ++col)
    {
        DeColumn *column = &segment->column[col];

        if (col > 0)
            appendStringInfoChar(&json, ',');
        appendStringInfo(&json, "{\"type_oid\":%u,\"typmod\":%d,\"width\":%u,\"encoding\":%u,\"compression\":%u,\"raw_bytes\":%u,\"stored_bytes\":%u,\"minimum\":",
                         column->type, column->typmod, column->width, column->encoding,
                         column->compression, column->raw_bytes, column->stored_bytes);
        if (column->flags & DE_HAS_ZONE)
            appendStringInfo(&json, INT64_FORMAT, column->minimum);
        else
            appendStringInfoString(&json, "null");
        appendStringInfoString(&json, ",\"maximum\":");
        if (column->flags & DE_HAS_ZONE)
            appendStringInfo(&json, INT64_FORMAT, column->maximum);
        else
            appendStringInfoString(&json, "null");
        appendStringInfoChar(&json, '}');
    }
    appendStringInfoString(&json, "]}");
    MemoryContextSwitchTo(caller);
    copy = pstrdup(json.data);
    MemoryContextDelete(temporary);
    result = DirectFunctionCall1(jsonb_in, CStringGetDatum(copy));
    pfree(copy);
    PG_FREE_IF_COPY(anchor, 0);
    PG_RETURN_DATUM(result);
}
