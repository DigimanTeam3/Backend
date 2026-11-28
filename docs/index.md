---
title: DigiMan Team 3 Backend
---

# DigiMan Team 3 Backend

DigiMan helps Japanese residents in Seoul find local events, meet companions, and collect experience cards. This site documents the backend. FastAPI serves the API and Supabase provides PostgreSQL, database functions, and image storage.

| Area | Entry points |
| --- | --- |
| Events and map coordinates | `GET /api/events`, `GET /api/events/map` |
| Authentication | Demo guest login and LINE OAuth |
| Participation and rewards | Check-in, mission submissions, badges, and experience cards |
| Companion matching | Recruitment posts, applications, and organizer acceptance |
| Concierge | Voice transcription, event search, saved conditions, and notification reads |

## Integration

1. Run FastAPI with a development Supabase project following the [repository README](https://github.com/DigimanTeam3/Backend#local-development).
2. Open `/api/docs` or download `/api/openapi.json` from your API host.
3. Check `/api/health` and `/api/health/db`. On a deployed frontend, verify the health request returns JSON through its proxy.
4. Use the [frontend contract issue](https://github.com/DigimanTeam3/Backend/issues/3) for cross-repository integration.

Demo readiness depends on verifying a guest session, event check-in, mission submission, and experience card retrieval against the integrated deployment. Verify LINE OAuth callbacks on the deployed frontend. Saved conditions and notification reads are implemented. Automatic LINE delivery and chat creation need separate implementation and verification.

## Selected-event helper

`POST /api/concierge/helper` accepts `{"eventId": 25, "question": "どこで開催されますか？"}`.
It returns `eventId`, a Japanese `answer`, and `citations` containing event fact
keys and their stored values. `notInSource` is true when a requested fact cannot
be confirmed. Topics include dates, hours, venue, fee, official URL, and required
reservation. The helper shares the search message rate limit and adds a 4 KiB
request limit. The optional model receives only the question to select topics.
The server renders answers from event facts, and common questions also work
with no configured provider. No external URL is fetched.
