"""
GQL-запросы для Twitch API.
Raw GQL с проверенными рабочими запросами.
"""

# ─── Кто мы (проверка токена) ─────────────────────────────
CURRENT_USER_QUERY = {
    "query": "{ currentUser { id login displayName } }"
}

# ─── Топ стримов с тегом DropsEnabled ────────────────────
TOP_DROPS_STREAMS_QUERY = {
    "query": """
    {
        streams(first: 30, options: { freeformTags: ["DropsEnabled"] }) {
            edges {
                node {
                    id
                    broadcaster { id login displayName }
                    game { id displayName slug }
                    viewersCount
                    freeformTags { name }
                }
            }
        }
    }
    """
}

# ─── Стримы конкретной игры ──────────────────────────────
GAME_STREAMS_QUERY = """
query ($gameName: String!) {
    game(name: $gameName) {
        id
        displayName
        streams(first: 30, options: { sort: VIEWER_COUNT }) {
            edges {
                node {
                    id
                    broadcaster { id login displayName }
                    viewersCount
                    freeformTags { name }
                }
            }
        }
    }
}
"""

# ─── Инвентарь дропов ────────────────────────────────────
INVENTORY_QUERY = {
    "query": """
    {
        currentUser {
            inventory {
                dropCampaignsInProgress {
                    id
                    game { displayName }
                    timeBasedDrops {
                        id
                        name
                        requiredMinutesWatched
                        self {
                            currentMinutesWatched
                            isClaimed
                            dropInstanceID
                        }
                        benefitEdges {
                            benefit { id name }
                        }
                    }
                }
                gameEventDrops {
                    id
                    name
                    totalCount
                    game { displayName }
                }
            }
        }
    }
    """
}

# ─── Клейм дропа ─────────────────────────────────────────
CLAIM_DROP_QUERY = """
mutation ($input: ClaimDropRewardsInput!) {
    claimDropRewards(input: $input) {
        status
        isUserAccountConnected
        error {
            code
            message
        }
    }
}
"""

# ─── Информация о канале (проверка онлайн) ────────────────
CHANNEL_QUERY = """
query ($login: String!) {
    user(login: $login) {
        id
        login
        displayName
        stream {
            id
            viewersCount
            game { id displayName }
        }
    }
}
"""

# ─── Засчитывание минут просмотра (Spade Events) ──────────
SEND_SPADE_EVENTS_MUTATION = """
mutation SendEvents($input: SendSpadeEventsInput!) {
    sendSpadeEvents(input: $input) {
        statusCode
    }
}
"""

# ─── Playback-токен для Drops Pulse (реальная сессия просмотра) ───
PLAYBACK_TOKEN_QUERY = """
query ($login: String!) {
    streamPlaybackAccessToken(
        channelName: $login,
        params: { platform: "web", playerBackend: "mediaplayer", playerType: "site" }
    ) {
        value
        signature
    }
}
"""

# ─── Кампании конкретного стримера (поиск эксклюзивов) ────
CHANNEL_DROPS_QUERY = """
query ($channelID: ID!) {
    channel(id: $channelID) {
        viewerDropCampaigns {
            id
            name
            status
            timeBasedDrops {
                id
                name
                requiredMinutesWatched
            }
        }
    }
}
"""

# ─── Все активные кампании и их условия (с каналами) ────────
ALL_DROP_CAMPAIGNS_QUERY = """
query {
    currentUser {
        dropCampaigns {
            id
            name
            status
            game { displayName }
            allow {
                isEnabled
                channels {
                    id
                    name
                    displayName
                }
            }
            timeBasedDrops {
                id
                name
                requiredMinutesWatched
                benefitEdges {
                    benefit { id name }
                }
            }
        }
    }
}
"""

# ─── Батч-проверка онлайн-статуса списка стримеров ─────────
BATCH_USERS_STREAM_QUERY = """
query ($logins: [String!]) {
    users(logins: $logins) {
        id
        login
        displayName
        stream {
            id
            viewersCount
            game { id displayName }
        }
    }
}
"""

