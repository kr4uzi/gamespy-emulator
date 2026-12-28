#pragma once
#include "asio.h"
#include <optional>
#include <map>
#include <string>

namespace gamespy {
	class Sessions;
	using GameSecrets = std::map<std::string, std::string, std::less<>>;
	class PlayerDB;

	class StatsServer {
		static constexpr std::uint16_t PORT = 29920; // gamestats.gamespy.com, *s.gamestats.gamespy.com
		boost::asio::ip::tcp::acceptor m_Acceptor;
		Sessions& m_Sessions;
		std::optional<boost::asio::ip::tcp::endpoint> m_SnapshotEndpoint;
		const GameSecrets m_Secrets;
		PlayerDB& m_PlayerDB;

	public:
		StatsServer(boost::asio::io_context& context, GameSecrets secrets, PlayerDB& playerDB, std::optional<boost::asio::ip::tcp::endpoint> snapshotEndpoint, Sessions& sessions);
		~StatsServer();

		boost::asio::awaitable<void> AcceptClients();

	private:
		boost::asio::awaitable<void> HandleIncoming(boost::asio::ip::tcp::socket socket);
	};
}