redis-roaring [![Coverage Status](https://coveralls.io/repos/github/aviggiano/redis-roaring/badge.svg?branch=master)](https://coveralls.io/github/aviggiano/redis-roaring?branch=master) [![CI/CD](https://github.com/aviggiano/redis-roaring/actions/workflows/ci.yml/badge.svg)](https://github.com/aviggiano/redis-roaring/actions/workflows/ci.yml) [![Static Badge](https://img.shields.io/badge/documentation-passing-blue)](https://redisroaring.com)
===========
[Redis 8.12](https://github.com/redis/redis/releases/tag/8.12.0) adds native Roaring bitmaps to Redis Open Source. For new deployments, [use native Redis bitmaps](https://redis.io/docs/latest/develop/data-types/strings/bitmaps/#roaring-compressed-bitmaps) on Redis 8.12 or later. If you already use the module, [migrate from redis-roaring](docs/guide/migrate-to-redis.md).

**redis-roaring is in maintenance mode.** Maintenance focuses on critical fixes and migration support.

## Intro

redis-roaring is a standalone Redis module that implements Roaring bitmap commands using [CRoaring](https://github.com/RoaringBitmap/CRoaring).

## Dependencies

- CRoaring (bitmap compression library used by this redis module)
- cmake (build tools needed for compiling the source code)
- redis (server needed for integration tests)
- hiredis (redis client library needed for performance tests)

## Redis Version Compatibility

This module is intended to support **Redis 6.2 and 7.0** (the versions we test in CI).

- **Redis 7.4+**: Full feature support including custom ACL categories, command ACL categories, and command introspection
- **Redis 7.2 - 7.3**: Command introspection and command ACL categories supported
- **Redis 7.0 - 7.1**: Command introspection (COMMAND INFO, COMMAND DOCS) supported
- **Redis 6.2**: Core roaring bitmap functionality supported

The module automatically detects the Redis version at runtime and adjusts its behavior accordingly:
- Command metadata (via `RedisModule_SetCommandInfo`) is only registered on Redis 7.0+
- Command ACL categories (via `RedisModule_SetCommandACLCategories`) are only set on Redis 7.2+
- Custom ACL categories (via `RedisModule_AddACLCategory`) are only registered on Redis 7.4+

All core roaring bitmap commands work on Redis 6.0+.

## Getting started

Use these instructions to build the standalone module for an existing deployment.

```
$ git clone https://github.com/aviggiano/redis-roaring.git
$ cd redis-roaring/
$ ./configure.sh
$ cd dist
$ ./redis-server ./redis.conf
```
then you can open another terminal and use `./redis-cli` to connect to the redis server

## Docker

Run the standalone module in a container with Docker.

```bash
docker run -p 6379:6379 aviggiano/redis-roaring:latest
```

## Tests

Run the `test.sh` script for unit tests, integration tests and performance tests.
The performance tests can take a while, since they run on a real dataset of integer values.

## Migrating to Redis native bitmaps

The [migration guide](docs/guide/migrate-to-redis.md) covers application command changes, dry runs, and copying `R.*` and `R64.*` bitmap keys with [`tools/redis-bitmap-migrate.py`](tools/redis-bitmap-migrate.py).

Run the migrator contract tests with:

```bash
python3 -m py_compile tools/redis-bitmap-migrate.py tests/integration/redis-bitmap-migrate.py
python3 tests/integration/redis-bitmap-migrate.py
```

The default test run uses fake RESP servers to verify the public-command
contract. Real Redis-to-native integration tests are enabled when
`REDIS_NATIVE_SERVER`, `REDIS_ROARING_SERVER`, and `REDIS_ROARING_MODULE` point
to built binaries.

## Fuzzing

redis-roaring includes fuzz testing using libFuzzer with AddressSanitizer and UndefinedBehaviorSanitizer. Five fuzz targets cover 32-bit operations, 64-bit operations, complex bitwise operations, data parsing, and BITOP key-discovery metadata. Fuzzing runs automatically on every push to master.

Build and run fuzzers locally with `./scripts/build_fuzzers.sh` (requires Clang). Run individual fuzzers with `./scripts/run_fuzzer.sh <fuzzer_name> <duration>` or all fuzzers with `./scripts/run_all_fuzzers.sh`.

See [docs/fuzzing.md](docs/fuzzing.md) for complete documentation.

## API

See the [module command reference](docs/commands/index.md) for syntax, parameters, and examples.

The following operations are supported

- `R.SETBIT` (same as [SETBIT](https://redis.io/commands/setbit))
- `R.GETBIT` (same as [GETBIT](https://redis.io/commands/getbit))
- `R.BITOP` (performs bitwise operations and returns the number of set bits in the result)
- `R.BITCOUNT` (same as [BITCOUNT](https://redis.io/commands/bitcount) without `start` and `end` parameters)
- `R.BITPOS` (same as [BITPOS](https://redis.io/commands/bitpos) without `start` and `end` parameters)
- `R.SETINTARRAY` (create a roaring bitmap from an integer array)
- `R.GETINTARRAY` (get an integer array from a roaring bitmap)
- `R.SETBITARRAY` (create a roaring bitmap from a bit array string)
- `R.GETBITARRAY` (get a bit array string from a roaring bitmap)

Additional commands

- `R.APPENDINTARRAY` (append integers to a roaring bitmap)
- `R.RANGEINTARRAY` (get an integer array from a roaring bitmap with `start` and `end`, so can implements paging)
- `R.SETRANGE` (set or append integer range to a roaring bitmap)
- `R.SETFULL` (fill up a roaring bitmap in integer)
- `R.STAT` (get statistical information of a roaring bitmap)
- `R.OPTIMIZE` (optimize a roaring bitmap)
- `R.MIN` (get minimal integer from a roaring bitmap, if key is not exists or bitmap is empty, return -1)
- `R.MAX` (get maximal integer from a roaring bitmap, if key is not exists or bitmap is empty, return -1)
- `R.DIFF` (get difference between two bitmaps)

64-bit bitmap commands (for handling values beyond 32-bit range)

- `R64.SETBIT` (64-bit version of SETBIT)
- `R64.GETBIT` (64-bit version of GETBIT)
- `R64.SETINTARRAY` (create a 64-bit roaring bitmap from an integer array)
- `R64.GETINTARRAY` (get an integer array from a 64-bit roaring bitmap)
- `R64.RANGEINTARRAY` (get an integer array from a 64-bit roaring bitmap with `start` and `end`)
- `R64.APPENDINTARRAY` (append integers to a 64-bit roaring bitmap)
- `R64.DIFF` (get difference between two 64-bit bitmaps)
- `R64.SETFULL` (fill up a 64-bit roaring bitmap)

Missing commands:

- `R.BITFIELD` (same as [BITFIELD](https://redis.io/commands/bitfield))

## API Example
```
$ redis-cli
# create a roaring bitmap with numbers from 1 to 99
127.0.0.1:6379> R.SETRANGE test 1 100

# get all the numbers as an integer array
127.0.0.1:6379> R.GETINTARRAY test

# fill up the roaring bitmap 
# because you need 2^32*4 bytes memory and a very long time
127.0.0.1:6379> R.SETFULL full

# use `R.RANGEINTARRAY` to get numbers from 100 to 1000 
127.0.0.1:6379> R.RANGEINTARRAY full 100 1000

# append numbers to an existing roaring bitmap
127.0.0.1:6379> R.APPENDINTARRAY test 111 222 3333 456 999999999 9999990
```

## Performance

These benchmarks compare the standalone module with uncompressed, string-backed Redis bitmaps on CRoaring's `census1881` dataset. Performance tests run automatically on pushes to the master branch.

<!-- BEGIN_PERFORMANCE -->
|               OP |     TIME/OP (us) |     ST.DEV. (us) |
| ---------------- | ---------------- | ---------------- |
|         R.SETBIT |            42.64 |            16.33 |
|       R64.SETBIT |            42.70 |            15.02 |
|           SETBIT |            40.87 |            14.60 |
|         R.GETBIT |            41.50 |             8.55 |
|       R64.GETBIT |            41.30 |             8.73 |
|           GETBIT |            40.83 |             7.82 |
|       R.BITCOUNT |            50.72 |             0.08 |
|     R64.BITCOUNT |            52.15 |             0.20 |
|         BITCOUNT |            66.18 |             0.14 |
|         R.BITPOS |            49.52 |             0.09 |
|       R64.BITPOS |            49.81 |             0.09 |
|           BITPOS |            54.86 |             0.21 |
|      R.BITOP NOT |            91.93 |             1.51 |
|    R64.BITOP NOT |            97.38 |             1.45 |
|        BITOP NOT |           213.41 |             1.25 |
|      R.BITOP AND |            45.06 |             0.24 |
|    R64.BITOP AND |            44.88 |             0.19 |
|        BITOP AND |           281.79 |             4.66 |
|       R.BITOP OR |            56.91 |             1.25 |
|     R64.BITOP OR |            56.56 |             0.71 |
|         BITOP OR |           378.82 |             6.17 |
|      R.BITOP XOR |            56.48 |             1.13 |
|    R64.BITOP XOR |            56.76 |             0.69 |
|        BITOP XOR |           223.28 |             3.02 |
|    R.BITOP ANDOR |            44.66 |             0.24 |
|  R64.BITOP ANDOR |            45.46 |             0.20 |
|      BITOP ANDOR |           430.68 |             7.20 |
|      R.BITOP ONE |            54.64 |             0.66 |
|    R64.BITOP ONE |            61.94 |             0.84 |
|        BITOP ONE |           364.67 |             5.87 |
|            R.MIN |            38.67 |             0.20 |
|          R64.MIN |            38.05 |             0.05 |
|              MIN |            37.55 |             0.05 |
|            R.MAX |            37.52 |             0.05 |
|          R64.MAX |            37.62 |             0.05 |
|              MAX |            38.24 |             0.08 |
<!-- END_PERFORMANCE -->
