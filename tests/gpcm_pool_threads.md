# One or two GameSpy event loops

This experiment lives on the `test/gpcm-concurrency` branch. The normal build uses one event loop by default. Set `GPCM_IO_THREADS=2` to run the player loop on a second thread.

| Loop | Services | Exclusive state |
| --- | --- | --- |
| Directory | Master, browser, CD key, admin HTTP | GameDB, game server lists, browser subscriptions, BF2 ranking connections |
| Players | Login, search, stats, public HTTP | PlayerDB, player connections, profile write permits |

Both modes use the same startup code. The directory passes a copy of the game secrets and optional BF2 connection parameters to the player loop. Each loop tracks, cancels and drains its own clients. The admission budget is shared across the two registries.

## Benchmark

The [workflow](../.github/workflows/gpcm-pool.yml) applies [the test patch](gpcm_pool.patch) to the runner's checkout before compiling. This raises the shared capacity from 4,096 to 12,288 for the experiment, enables the MySQL pool settings and write semaphore, and adds timing counters. Use the instrumented executable only for local tests. The pool and semaphore environment settings require the patch.

Each Linux runner uses its own local MySQL service and four fresh schemas. The runners use the same checked executable, with the mode and pool order balanced across A through D.

| Environment setting | Values in the experiment |
| --- | --- |
| `GPCM_IO_THREADS` | 1 or 2 |
| `GPCM_TEST_POOL` | 8 or 32 |
| `GPCM_WRITE_LIMIT` | 6 for pool 8, 28 for pool 32 |

The [driver](gpcm_pool_threads.py) verifies 10,000 authenticated players and the size of the pool. Each configuration runs 16 bursts of 10,000 profile changes. Half run with player traffic alone. Half add three independent processes, one each for admin HTTP, UDP availability and a browser list of 32 synthetic servers. Each process schedules 40 requests at 25 ms intervals over the first second of a mixed burst. The browser probe checks response framing and length. The C++ session test checks browser content.

Two additional clients time login requests 50 ms after the first and last profile sends. The interval starts after the TCP handshake and challenge. The initial login wave is timed separately. A burst ends when the driver has all the profile replies. The driver compares the stored rows against the expected values after each burst, outside the timed interval. It verifies loop thread IDs, peak write concurrency, completed updates and clean shutdown.

Each `THREAD_DATA` log entry represents one burst. Times for login, connection acquisition, query, send span, burst duration and emulator CPU are in milliseconds. Each directory sample contains the actual start offset and total request time in microseconds. Use offsets to filter for requests that started before the burst ended. Compare the two modes within each runner and pool. The caller, emulator and database share CPU time on the same runner.
