#pragma once
#include "core/config.h"
#include "net/socket.h"
#include <string>

#if APP_LOGGING            // defined by core/config.h
#include "core/logger.h"
#endif

#ifdef USE_SSL             // -DUSE_SSL in build_command.txt
#include "net/tls.h"
#endif
