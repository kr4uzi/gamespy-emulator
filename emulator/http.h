#pragma once
#ifndef _GAMESPY_EMULATOR_HTTP_H_
#define _GAMESPY_EMULATOR_HTTP_H_
#include "asio.h"

namespace gamespy {
	class Sessions;
	class PlayerDB;
	
	class HttpServer {
		boost::asio::ip::tcp::acceptor m_Acceptor;
		PlayerDB& m_PlayerDB;
		Sessions& m_Sessions;

	public:
		HttpServer(boost::asio::io_context& context, PlayerDB& playerDB, Sessions& sessions);
		~HttpServer();

		boost::asio::awaitable<void> AcceptClients();

	private:
		boost::asio::awaitable<void> HandleIncoming(boost::asio::ip::tcp::socket socket);
	};
}
#endif
