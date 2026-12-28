#pragma once
#include "asio.h"
#include "task.h"
#include <iostream>
#include <cstddef>
#include <memory>
#include <set>
#include <semaphore>

namespace gamespy {
	// Used on the io_context thread. Keep every spawned session cancellable and
	// wait for its coroutine to finish before releasing the shared databases.
	class Sessions {
		// The two registries share only this admission budget. Timers, sets and
		// cancellation signals stay on the executor that owns the session.
		using Budget = std::counting_semaphore<>;
		struct Ticket {
			std::shared_ptr<Budget> budget;
			boost::asio::cancellation_signal signal;
			~Ticket() { if (budget) budget->release(); }
		};

		struct State {
			boost::asio::steady_timer drained;
			std::set<std::shared_ptr<Ticket>> active;
			const std::shared_ptr<Budget> slots;
			bool stopped = false;

			State(boost::asio::any_io_executor executor, std::size_t maxActive)
				: drained(executor, boost::asio::steady_timer::time_point::max()), slots(std::make_shared<Budget>(maxActive)) {}
			State(boost::asio::any_io_executor executor, std::shared_ptr<Budget> budget)
				: drained(executor, boost::asio::steady_timer::time_point::max()), slots(std::move(budget)) {}
		};
		std::shared_ptr<State> m_State;

		static task<void> Run(std::shared_ptr<State> state, task<void> session)
		{
			// Stop may run before co_spawn dispatches the first coroutine step.
			if (!state->stopped) co_await std::move(session);
		}

	public:
		explicit Sessions(boost::asio::any_io_executor executor, std::size_t limit = 4096)
			: m_State(std::make_shared<State>(executor, limit)) {}

		void Spawn(task<void> session)
		{
			auto state = m_State;
			if (state->stopped) return;
			auto ticket = std::make_shared<Ticket>();
			if (!state->slots->try_acquire()) return;
			ticket->budget = state->slots;
			state->active.insert(ticket);
			try {
				boost::asio::co_spawn(state->drained.get_executor(), Run(state, std::move(session)),
					boost::asio::bind_cancellation_slot(ticket->signal.slot(), [state, ticket](std::exception_ptr error) {
						state->active.erase(ticket);
						if (state->active.empty()) state->drained.cancel();
						if (error) {
							try { std::rethrow_exception(error); }
							catch (const boost::system::system_error& e) {
								if (e.code() != boost::asio::error::operation_aborted)
									std::cerr << "[session] " << e.what() << '\n';
							}
							catch (const std::exception& e) { std::cerr << "[session] " << e.what() << '\n'; }
							catch (...) { std::cerr << "[session] unknown exception\n"; }
						}
					}));
			}
			catch (...) {
				state->active.erase(ticket);
				if (state->active.empty()) state->drained.cancel();
				throw;
			}
		}

		Sessions(boost::asio::any_io_executor executor, const Sessions& peer)
			: m_State(std::make_shared<State>(executor, peer.m_State->slots)) {}

		void Stop()
		{
			if (m_State->stopped) return;
			m_State->stopped = true;
			// Emitting may complete a session; retain signals during the iteration.
			const auto pending = m_State->active;
			for (const auto& ticket : pending)
				ticket->signal.emit(boost::asio::cancellation_type::all);
		}

		task<void> Wait()
		{
			auto state = m_State;
			while (!state->active.empty())
				co_await state->drained.async_wait(boost::asio::as_tuple(boost::asio::use_awaitable));
		}
	};
}
