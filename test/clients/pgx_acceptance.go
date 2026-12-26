// SPDX-License-Identifier: MIT
// Exercise the actual pgx extended protocol against DUGRES heap and column tables.
package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"math/big"
	"os"
	"reflect"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgconn/ctxwatch"
	"github.com/jackc/pgx/v5/pgtype"
)

type fixture struct {
	id     int64
	bound  int64
	date   pgtype.Date
	amount pgtype.Numeric
	blob   []byte
	label  string
	array  []pgtype.Int4
}

func require(ok bool, message string) {
	if !ok {
		panic(message)
	}
}

func checked(err error) {
	if err != nil {
		panic(err)
	}
}

func date(days int) pgtype.Date {
	return pgtype.Date{Time: time.Date(2000, 1, 1, 0, 0, 0, 0, time.UTC).AddDate(0, 0, days), Valid: true}
}

func sameDate(a, b pgtype.Date) bool {
	return a.Valid == b.Valid && (!a.Valid || (a.InfinityModifier == b.InfinityModifier &&
		(a.InfinityModifier != pgtype.Finite || a.Time.Equal(b.Time))))
}

func rational(n pgtype.Numeric) *big.Rat {
	if !n.Valid || n.NaN || n.InfinityModifier != pgtype.Finite {
		return nil
	}
	v := new(big.Rat).SetInt(n.Int)
	power := new(big.Int).Exp(big.NewInt(10), big.NewInt(int64(abs(n.Exp))), nil)
	if n.Exp < 0 {
		return v.Quo(v, new(big.Rat).SetInt(power))
	}
	return v.Mul(v, new(big.Rat).SetInt(power))
}

func abs(n int32) int32 {
	if n < 0 {
		return -n
	}
	return n
}

func queryFixtures(ctx context.Context, conn *pgx.Conn, name string, wanted []fixture) {
	statement := "read_" + name
	_, err := conn.Prepare(ctx, statement, "SELECT id,bound,d,amount,payload,label,items FROM "+name+" WHERE id >= $1 ORDER BY id")
	checked(err)
	rows, err := conn.Query(ctx, statement, pgx.QueryResultFormats{1, 1, 1, 1, 1, 1, 1}, int64(0))
	checked(err)
	defer rows.Close()
	for _, field := range rows.FieldDescriptions() {
		require(field.Format == 1, "a named prepared result did not use the binary protocol")
	}
	index := 0
	for rows.Next() {
		require(index < len(wanted), "too many typed rows")
		var got fixture
		checked(rows.Scan(&got.id, &got.bound, &got.date, &got.amount, &got.blob, &got.label, &got.array))
		want := wanted[index]
		require(got.id == want.id && got.bound == want.bound && sameDate(got.date, want.date), "integer or DATE result differs")
		require(rational(got.amount).Cmp(rational(want.amount)) == 0, "exact numeric result differs")
		require(bytes.Equal(got.blob, want.blob) && got.label == want.label && reflect.DeepEqual(got.array, want.array), "bytea, UTF-8 or nullable array result differs")
		index++
	}
	checked(rows.Err())
	require(index == len(wanted), "missing typed rows")
}

func rejected(ctx context.Context, config *pgx.ConnConfig, kind string) {
	conn, err := pgx.ConnectConfig(ctx, config)
	if conn != nil {
		conn.Close(context.Background())
	}
	require(err != nil, "connection accepted invalid "+kind)
	if kind == "password" {
		var pgErr *pgconn.PgError
		require(errors.As(err, &pgErr) && pgErr.Code == "28P01", "wrong password failed without a server authentication rejection")
	} else {
		var certificateErr *tls.CertificateVerificationError
		require(errors.As(err, &certificateErr), "invalid TLS peer failed without certificate verification")
	}
}

func run() map[string]any {
	ctx, cancel := context.WithTimeout(context.Background(), 45*time.Second)
	defer cancel()
	config, err := pgx.ParseConfig("")
	checked(err)
	require(config.TLSConfig != nil && !config.TLSConfig.InsecureSkipVerify, "certificate verification is required")
	require(len(config.Fallbacks) == 0, "TLS fallback is forbidden in this acceptance")
	config.DefaultQueryExecMode = pgx.QueryExecModeCacheStatement
	config.BuildContextWatcherHandler = func(conn *pgconn.PgConn) ctxwatch.Handler {
		return &pgconn.CancelRequestContextWatcherHandler{Conn: conn, DeadlineDelay: 3 * time.Second}
	}
	wrongPassword := config.Copy()
	wrongPassword.Password = "invalid-acceptance-password"
	rejected(ctx, wrongPassword, "password")
	wrongHostname := config.Copy()
	wrongHostname.TLSConfig.ServerName = "invalid.dugres.test"
	rejected(ctx, wrongHostname, "hostname")
	wrongCA := config.Copy()
	certificate, err := os.ReadFile(os.Getenv("DUGRES_PGX_WRONG_CA"))
	checked(err)
	wrongCA.TLSConfig.RootCAs = x509.NewCertPool()
	require(wrongCA.TLSConfig.RootCAs.AppendCertsFromPEM(certificate), "invalid test CA fixture")
	rejected(ctx, wrongCA, "CA")
	conn, err := pgx.ConnectConfig(ctx, config)
	checked(err)
	defer conn.Close(context.Background())
	var tlsEnabled, superuser bool
	checked(conn.QueryRow(ctx, "SELECT ssl,current_setting('is_superuser')::boolean FROM pg_stat_ssl WHERE pid=pg_backend_pid()").Scan(&tlsEnabled, &superuser))
	require(tlsEnabled && !superuser, "the application must use verified TLS without superuser privileges")
	var offload string
	checked(conn.QueryRow(ctx, "SHOW dugres.enabled").Scan(&offload))
	require(offload == "off", "this test scopes acceptance to the column AM with Velox offloading disabled")
	checks := map[string]bool{"tls_verified": true, "scram_password_rejection": true,
		"wrong_hostname_rejection": true, "wrong_ca_rejection": true, "non_superuser_application": true}
	var exact pgtype.Numeric
	checked(exact.Scan("123456789012345678901234567890.12345678901234567890"))
	fixtures := []fixture{}
	dates := []pgtype.Date{date(-128), date(127), date(-32768), date(32767), date(-32769), date(32768),
		{Valid: true, InfinityModifier: pgtype.Infinity}, {Valid: true, InfinityModifier: pgtype.NegativeInfinity}, {}}
	for i, d := range dates {
		bound := int64(math.MinInt64)
		if i%2 == 1 {
			bound = math.MaxInt64
		}
		fixtures = append(fixtures, fixture{int64(i), bound, d, exact, []byte{0, 1, 127, 128, 255},
			"DUGRES \u00e9 \u4e2d \U0001f642", []pgtype.Int4{{Int32: -2147483648, Valid: true}, {}, {Int32: 2147483647, Valid: true}}})
	}
	for _, storage := range []string{"heap", "colstore"} {
		name := "pgx_" + storage
		_, err = conn.Exec(ctx, "CREATE TABLE "+name+" (id bigint PRIMARY KEY,bound bigint,d date,amount numeric,payload bytea,label text,items integer[]) USING "+storage)
		checked(err)
		_, err = conn.Prepare(ctx, "insert_"+storage, "INSERT INTO "+name+" VALUES ($1,$2,$3,$4,$5,$6,$7)")
		checked(err)
		// Individual inserts create actual DATE segments with one-, two- and four-byte widths.
		for _, f := range fixtures {
			_, err = conn.Exec(ctx, "insert_"+storage, f.id, f.bound, f.date, f.amount, f.blob, f.label, f.array)
			checked(err)
		}
		queryFixtures(ctx, conn, name, fixtures)
		var prepared int
		checked(conn.QueryRow(ctx, "SELECT count(*) FROM pg_prepared_statements WHERE name=$1 AND NOT from_sql", "insert_"+storage).Scan(&prepared))
		require(prepared == 1, "named statement was not created through the extended protocol")
		copyRows := make([][]any, 257)
		for i := range copyRows {
			f := fixtures[i%len(fixtures)]
			copyRows[i] = []any{int64(1000 + i), f.bound, f.date, f.amount, f.blob, f.label, f.array}
		}
		count, err := conn.CopyFrom(ctx, pgx.Identifier{name}, []string{"id", "bound", "d", "amount", "payload", "label", "items"}, pgx.CopyFromRows(copyRows))
		checked(err)
		require(count == int64(len(copyRows)), "binary COPY row count differs")
		var copied, distinct int
		checked(conn.QueryRow(ctx, "SELECT count(*),count(DISTINCT id) FROM "+name+" WHERE id >= 1000").Scan(&copied, &distinct))
		require(copied == 257 && distinct == 257, "binary COPY contents differ")
		checked(conn.QueryRow(ctx, "SELECT count(*) FROM "+name+" copied JOIN "+name+
			" original ON original.id=(copied.id-1000)%9 WHERE copied.id>=1000 AND "+
			"(copied.bound,copied.d,copied.amount,copied.payload,copied.label,copied.items) IS DISTINCT FROM "+
			"(original.bound,original.d,original.amount,original.payload,original.label,original.items)").Scan(&copied))
		require(copied == 0, "binary COPY changed a typed field or NULL element")
		tx, err := conn.Begin(ctx)
		checked(err)
		_, err = tx.Exec(ctx, "UPDATE "+name+" SET label=$1 WHERE id=0", "committed")
		checked(err)
		nested, err := tx.Begin(ctx)
		checked(err)
		_, err = nested.Exec(ctx, "DELETE FROM "+name+" WHERE id=1")
		checked(err)
		checked(nested.Rollback(ctx))
		checked(tx.Commit(ctx))
		var label string
		checked(conn.QueryRow(ctx, "SELECT label FROM "+name+" WHERE id=0").Scan(&label))
		require(label == "committed", "transaction commit failed")
		checked(conn.QueryRow(ctx, "SELECT count(*) FROM "+name+" WHERE id=1").Scan(&copied))
		require(copied == 1, "nested transaction did not roll back to its savepoint")
		tx, err = conn.Begin(ctx)
		checked(err)
		_, err = tx.Exec(ctx, "DELETE FROM "+name)
		checked(err)
		checked(tx.Rollback(ctx))
		checked(conn.QueryRow(ctx, "SELECT count(*) FROM "+name).Scan(&copied))
		require(copied == len(fixtures)+257, "full transaction rollback lost rows")
	}
	checks["heap_and_colstore_typed_binary_results"] = true
	checks["int64_bounds_date_infinities_null_numeric_bytea_utf8_arrays"] = true
	checks["named_prepared_extended_protocol"] = true
	checks["binary_copy_257_rows_per_table"] = true
	checks["commit_savepoint_and_full_rollback"] = true
	var am string
	checked(conn.QueryRow(ctx, "SELECT amname FROM pg_class JOIN pg_am ON relam=pg_am.oid WHERE pg_class.oid='pgx_colstore'::regclass").Scan(&am))
	require(am == "colstore", "the column table does not use the actual column access method")
	checks["actual_colstore_access_method"] = true
	pid := conn.PgConn().PID()
	sleepContext, stop := context.WithTimeout(ctx, 150*time.Millisecond)
	started := time.Now()
	_, err = conn.Exec(sleepContext, "SELECT pg_sleep(5)")
	stop()
	var canceled *pgconn.PgError
	require(errors.As(err, &canceled) && canceled.Code == "57014", "context did not deliver a server query cancellation")
	require(time.Since(started) < 3*time.Second, "server cancellation exceeded its deadline")
	var one int
	checked(conn.QueryRow(ctx, "SELECT 1").Scan(&one))
	require(one == 1 && conn.PgConn().PID() == pid && conn.PgConn().TxStatus() == 'I', "the canceled connection could not be reused")
	checks["context_cancellation_and_same_connection_reuse"] = true
	return map[string]any{"status": "passed", "checks": checks, "typed_rows_per_table": len(fixtures),
		"copied_rows_per_table": 257, "column_access_method": am, "automatic_velox_offloading": false}
}

func main() {
	defer func() {
		if err := recover(); err != nil {
			fmt.Fprintln(os.Stderr, "DUGRES pgx acceptance failed:", err)
			os.Exit(1)
		}
	}()
	checked(json.NewEncoder(os.Stdout).Encode(run()))
}
