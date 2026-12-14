EVENT_PARTICIPANTS_QUERY = """
    query EventEntrants($slug: String, $page: Int!) {
        event(slug: $slug) {
            id
            name
            startAt
            tournament {
                name
                venueAddress
                venueName
            }
            entrants(query: {
                page: $page
                perPage: 75
            }) {
                pageInfo {
                    total
                }
                nodes {
                    id
                    participants {
                        id
                        gamerTag
                        user {
                            authorizations(types: DISCORD) {
                                externalId
                                externalUsername
                            }
                        }
                    }
                }
            }
        }
    }
"""
