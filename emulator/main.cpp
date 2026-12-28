#include "asio.h"
#include "emulator.h"
#include <csignal>
#include <cstdlib>
#include <thread>
#include <string_view>
#include <stdexcept>
#include <iostream>
#include <print>

int main(int argc, char* argv[])
{
	try {
		const auto* mode = std::getenv("GPCM_IO_THREADS");
		const std::string_view threads = mode ? mode : "1";
		if (threads != "1" && threads != "2")
			throw std::invalid_argument("GPCM_IO_THREADS must be 1 or 2");
		boost::asio::io_context context, playerContext;
		gamespy::Emulator emulator{ context, threads == "2" ? playerContext : context };
		boost::asio::cancellation_signal shutdown;
		boost::asio::signal_set signals{ context, SIGINT, SIGTERM };
		bool stopping = false;
		int result = 0;
		signals.async_wait([&](auto error, auto) {
			if (error) return;
			stopping = true;
			std::println("SHUTDOWN REQUESTED");
			emulator.Stop();
			shutdown.emit(boost::asio::cancellation_type::all);
		});

		auto report = [&](std::exception_ptr error) {
			if (!error) return;
			try {
				std::rethrow_exception(error);
			} catch (const boost::system::system_error& e) {
				if (stopping && e.code() == boost::asio::error::operation_aborted) return;
				std::println(std::cerr, "[ERR] {}", e.what());
			} catch (const std::exception& e) {
				std::println(std::cerr, "[ERR] {}", e.what());
			}
			result = 1;
		};
		boost::asio::co_spawn(context, emulator.Launch(argc, argv),
			boost::asio::bind_cancellation_slot(shutdown.slot(), [&](std::exception_ptr error) {
				report(error);
				boost::asio::co_spawn(context, emulator.Shutdown(), [&](std::exception_ptr cleanupError) {
					report(cleanupError);
					signals.cancel();
				});
			}));
		// The directory loop awaits player cleanup. Keep the worker alive between
		// initialization, listener cancellation and the final database disconnect.
		std::jthread worker;
		auto guard = boost::asio::make_work_guard(playerContext);
		if (threads == "2")
			worker = std::jthread([&] { playerContext.run(); });
		context.run();
		guard.reset();
		if (worker.joinable()) worker.join();
		return result;
	} catch (const std::exception& e) {
		std::println(std::cerr, "[ERR] {}", e.what());
		return 1;
	}
}
