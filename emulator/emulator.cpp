#include "emulator.h"
#include "playerdb.sqlite.h"
#include "playerdb.mysql.h"
#include "gamedb.h"
#include "master.h"
#include "gpcm.h"
#include "gpsp.h"
#include "ms.h"
#include "key.h"
#include "stats.h"
#include "admin.h"
#include "bf2.h"
#include "utils.h"
#include "http.h"
#include <cstddef>
#include <print>
#include <iostream>
#include <fstream>
#include <boost/asio/experimental/awaitable_operators.hpp>

using namespace gamespy;

namespace {
	constexpr std::size_t admin_session_limit = 16;

	std::uint16_t parse_port(std::string_view text)
	{
		const auto port = utils::parse_uint32(text);
		if (!port || *port == 0 || *port > 65535)
			throw std::invalid_argument{ "port must be an integer between 1 and 65535" };
		return static_cast<std::uint16_t>(*port);
	}
}

Emulator::Emulator(boost::asio::io_context& context)
	: m_Context(context), m_Sessions(context.get_executor()),
	  m_AdminSessions(context.get_executor(), admin_session_limit)
{

}

Emulator::~Emulator()
{

}

task<void> Emulator::Launch(int argc, char* argv[])
{
	for (int i = 1; i < argc; i++) {
		auto arg = std::string_view{ argv[i] };
		if (arg == "-h" || arg == "-help" || arg == "/?" || arg == "--help") {
			std::println("Allowed options:");
			std::println("-h [--help]              : produces this message");
			std::println("-gamedb=<stdin|path>     : use game-database (json) from standard input or filepath");
			std::println("-playerdb=<sqlite3-file> : use given file as player database");
			std::println("-playerdb-host           : mysql hostname for player database (bf2stats compatible)");
			std::println("-playerdb-port           : mysql port (default: 3306)");
			std::println("-playerdb-username       : mysql username for player database");
			std::println("-playerdb-password       : the user's password");
			std::println("-playerdb-database       : the database name for the player database");
			std::println("");
			std::println("Stats server options:");
			std::println("-stats-host              : the snapshot server host (bf2stats)");
			std::println("-stats-port              : the snapshot server host port (bf2stats)");
			std::println("Note: This is currently an experimental feature with a hardcoded endpoint:");
			std::println("http://<stats-host>:<stats-port>/ASP/bf2statistics.php");
			std::println("");
			std::println("Admin server options (http)");
			std::println("-admin-user              : the username for the admin server (remote)");
			std::println("-admin-password          : the password for the admin server (remote)");
			std::println("-admin-port              : the port the admin server runs on (default: 8081)");
			std::println("[-admin-disabled]        : disables the admin server");
			std::println("Note: If no user and password is provided, the admin server will only be localhost only");
			std::println("");
			std::println("-http-enabled=true       : enable the http server for bf2 unlocks (default: false)");
			co_return;
		}
	}

	co_await InitGameDB(argc, argv);
	co_await InitPlayerDB(argc, argv);
	co_await InitAdminServer(argc, argv);
	co_await InitStatsServer(argc, argv);
	co_await InitHttpServer(argc, argv);

	m_MasterServer = std::make_unique<MasterServer>(m_Context, *m_GameDB);
	m_LoginServer = std::make_unique<LoginServer>(m_Context, *m_GameDB, *m_PlayerDB, m_Sessions);
	m_SearchServer = std::make_unique<SearchServer>(m_Context, *m_PlayerDB, m_Sessions);
	m_BrowserServer = std::make_unique<BrowserServer>(m_Context, *m_GameDB, m_Sessions);
	// cd-key server doesn't need db support as we accept all keys
	m_CDKeyServer = std::make_unique<CDKeyServer>(m_Context);

	using namespace boost::asio::experimental::awaitable_operators;
	auto wrap = [](std::string_view name, task<void> coro) -> task<void>
	{
		try {
			co_await std::move(coro);
		}
		catch (const std::exception& e)
		{
			std::println(std::cerr, "[{}][fatal] {}", name, e.what());
			throw;
		}
	};

	auto noop = []() -> task<void> { co_return; };

	co_await (
		wrap("master", m_MasterServer->Run())
		&& wrap("login", m_LoginServer->AcceptClients())
		&& wrap("search", m_SearchServer->AcceptClients())
		&& wrap("browser", m_BrowserServer->AcceptClients())
		&& wrap("cd-key", m_CDKeyServer->AcceptConnections())
		&& wrap("stats", m_StatsServer->AcceptClients())
		&& wrap("admin", m_AdminServer ? m_AdminServer->AcceptClients() : noop())
		&& wrap("http", m_HttpServer ? m_HttpServer->AcceptClients() : noop())
	);

}

void Emulator::Stop()
{
	m_Sessions.Stop();
	m_AdminSessions.Stop();
}

task<void> Emulator::Shutdown()
{
	Stop();
	co_await m_Sessions.Wait();
	co_await m_AdminSessions.Wait();
	if (m_GameDB) co_await m_GameDB->Disconnect();
	if (m_PlayerDB) co_await m_PlayerDB->Disconnect();
}

task<void> Emulator::InitGameDB(int argc, char* argv[])
{
	for (int i = 1; i < argc; i++) {
		auto arg = std::string_view{ argv[i] };
		if (arg.starts_with("-gamedb=")) {
			auto filename = arg.substr(8);
			if (filename == "stdin") {
				std::ostringstream oss;
				oss << std::cin.rdbuf();  // Blocks until EOF (Ctrl+D on Unix, Ctrl+Z on Windows)
				m_GameDB = std::make_unique<GameDBInMemory>(m_Context, nlohmann::json::parse(oss.str()));
			}
			else {
				auto file = std::ifstream{ filename.data() };
				m_GameDB = std::make_unique<GameDBInMemory>(m_Context, nlohmann::json::parse(file));
			}

			break;
		}
	}

	if (!m_GameDB) {
		std::println("[gamedb] no gamedb configured, using fallback");
		m_GameDB = std::make_unique<GameDBInMemory>(m_Context);
	}

	co_await m_GameDB->Connect();
}

task<void> Emulator::InitPlayerDB(int argc, char* argv[])
{
	auto params = boost::mysql::connect_params{};
	std::string host;
	std::optional<std::uint16_t> port;

	for (int i = 1; i < argc; i++) {
		auto arg = std::string_view{ argv[i] };
		if (arg.starts_with("-playerdb=")) {
			m_PlayerDB = std::make_unique<PlayerDBSQLite>(arg.substr(10));
			break;
		}
		else if (arg.starts_with("-playerdb-")) {
			if (arg.starts_with("-playerdb-host="))
				host = arg.substr(15);
			else if (arg.starts_with("-playerdb-port="))
				port = parse_port(arg.substr(15));
			else if (arg.starts_with("-playerdb-username="))
				params.username = arg.substr(19);
			else if (arg.starts_with("-playerdb-password="))
				params.password = arg.substr(19);
			else if (arg.starts_with("-playerdb-database="))
				params.database = arg.substr(19);
		}
	}

	if (!m_PlayerDB && !host.empty()) {
		if (port)
			params.server_address.emplace_host_and_port(host, *port);
		else
			params.server_address.emplace_host_and_port(host);

		auto mysqlDB = std::make_unique<gamespy::PlayerDBMySQL>(m_Context, std::move(params));
		m_PlayerDB = std::move(mysqlDB);
	}

	if (!m_PlayerDB && m_GameDB && co_await m_GameDB->HasGame("battlefield2")) {
		auto game = std::dynamic_pointer_cast<BF2>(co_await m_GameDB->GetGame("battlefield2"));
		if (game) {
			auto params = game->GetConnectionParams();
			if (params) {
				std::println("[emulator] using bf2 mysql params for playerdb");
				auto mysqlDB = std::make_unique<gamespy::PlayerDBMySQL>(m_Context, *params);
				m_PlayerDB = std::move(mysqlDB);
			}
		}
	}

	if (!m_PlayerDB) {
		std::println("[emulator] no playerdb configured, using players.sqlite3");
		m_PlayerDB = std::make_unique<PlayerDBSQLite>("players.sqlite3");
	}

	co_await m_PlayerDB->Connect();
}

task<void> Emulator::InitAdminServer(int argc, char* argv[])
{
	std::string username;
	std::string password;
	std::uint16_t port = 8081;
	for (int i = 1; i < argc; i++) {
		auto arg = std::string_view{ argv[i] };
		if (arg.starts_with("-admin-user=")) {
			username = arg.substr(12);
		}
		else if (arg.starts_with("-admin-password=")) {
			password = arg.substr(16);
		}
		else if (arg == "-admin-disabled" || arg == "-admin-disabled=true") {
			std::println("[admin] disabled");
			co_return;
		}
		else if (arg.starts_with("-admin-port=")) {
			port = parse_port(arg.substr(12));
		}
	}

	m_AdminServer = std::make_unique<AdminServer>(m_Context, *m_GameDB, *m_PlayerDB, username, password, port, m_AdminSessions);
	co_return;
}

task<void> Emulator::InitStatsServer(int argc, char* argv[])
{
	std::string host;
	std::optional<std::uint16_t> port;

	for (int i = 1; i < argc; i++) {
		auto arg = std::string_view{ argv[i] };
		if (arg.starts_with("-stats-host="))
			host = arg.substr(12);
		else if (arg.starts_with("-stats-port="))
			port = parse_port(arg.substr(12));
	}

	std::optional<boost::asio::ip::tcp::endpoint> snapshotEndpoint;
	if (host.empty() && port) host = "127.0.0.1";
	else if (!host.empty() && !port) port = 80;
	
	if (!host.empty() && port)
		snapshotEndpoint = boost::asio::ip::tcp::endpoint(boost::asio::ip::make_address(host), *port);

	m_StatsServer = std::make_unique<StatsServer>(m_Context, *m_GameDB, *m_PlayerDB, snapshotEndpoint, m_Sessions);
	co_return;
}

task<void> Emulator::InitHttpServer(int argc, char* argv[])
{
	for (int i = 1; i < argc; i++) {
		auto arg = std::string_view{ argv[i] };
		if (arg == "-http-enabled" || arg == "-http-enabled=true") {
			m_HttpServer = std::make_unique<HttpServer>(m_Context, *m_GameDB, *m_PlayerDB, m_Sessions);
			std::println("[http] enabled");
			break;
		}
	}

	co_return;
}
