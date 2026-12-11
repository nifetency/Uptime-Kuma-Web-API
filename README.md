# Uptime-Kuma-Web-API



## A REST API wrapper for [Uptime Kuma](https://github.com/louislam/uptime-kuma) using [Uptime-Kuma-API](https://github.com/lucasheld/uptime-kuma-api)

---

## EndPoints:

![Alt text](./images/1.png)
![Alt text](./images/2.png)

## How to use it:

---

### Environment Variables :

#### Required
You have to define these ENV VARS in order to connect to your KUMA server.

    KUMA_SERVER: The URL of your Uptime Kuma instance. ex: https://uptime.example.com
    KUMA_USERNAME: The username of your Uptime Kuma user
    KUMA_PASSWORD: The password of your Uptime Kuma user
    ADMIN_PASSWORD: An admin password to access the API

#### Optional
Additional configuration variables available

    ACCESS_TOKEN_EXPIRATION: Minutes the access token should be valid. Defaults to 8 days.
    SECRET_KEY: A secret value to encode JWTs with
    KUMA_MAX_CONNECTIONS: Uptime Kuma connections open at once, in use or idle. Connections stay open, logged in,
        and are shared between requests. Defaults to 10; more makes Kuma slower, not faster.
    KUMA_CONNECTION_WAIT: Seconds a request waits for a free connection before answering 503. Defaults to 60.
    KUMA_MAX_OPENING: New connections opened (connected and logged in) at once. Defaults to 2.
    KUMA_IDLE_TIMEOUT: Seconds an idle connection is kept. Defaults to 60.
    KUMA_CONNECTION_MAX_AGE: Seconds a connection is kept at most (its memory grows with every heartbeat). Defaults to 600.
    KUMA_CALL_TIMEOUT: Seconds a call to Kuma waits for its answer. Defaults to 20.
    KUMA_LOGIN_TIMEOUT: Seconds a login to Kuma waits for its answer (then 504). Defaults to 60.
    TRACEROUTE_INTERVAL: Seconds before a monitor's host is traced again (GET /monitors/traceroutes). Defaults to 300; 0 turns traceroutes off.
    TRACEROUTE_CONCURRENCY: Traceroutes run at once. Defaults to 4.
    TRACEROUTE_MAX_HOPS: Hops traced at most. Defaults to 30.
    TRACEROUTE_WAIT: Seconds to wait for each hop's answer. Defaults to 2.
    WORKERS: gunicorn workers. Defaults to 1.
    TIMEOUT: Seconds a gunicorn worker may go without a heartbeat before it is restarted. Defaults to 60.

Tests: `pip install pytest && python -m pytest tests` (no Uptime Kuma needed).

#### Note:

You have to define your ADMIN_PASSWORD or you wont be able to connect to your rest api.

You will connect with those credentials:

    username = admin
    password = <ADMIN_PASSWORD>

### Features:

- Multi user Kuma api ( without privilege YET!!) with a small SQLite db
- Easy to use REST API with most of the Uptime-Kuma features
- Swagger Docs
- Dockerized [Nife Uptime Kuma Web API image](https://hub.docker.com/r/nife123/uptime-kuma-web-api)
- Multi-architecture support (amd64, arm64)



## Installation

###  Using Docker Compose 

```yaml
version: "3.9"
services:
  kuma:
    container_name: uptime-kuma
    image: louislam/uptime-kuma:latest
    ports:
      - "3001:3001"
    restart: always
    volumes:
      - uptime-kuma:/app/data

  api:
    container_name: backend
    image: nife123/uptime-kuma-web-api:latest
    volumes:
      - api:/db
    restart: always
    environment:
      - KUMA_SERVER=http://kuma:3001
      - KUMA_USERNAME=test
      - KUMA_PASSWORD=123test.
      - ADMIN_PASSWORD=admin
    depends_on:
      - kuma
    ports:
      - "8000:8000"

volumes:
  uptime-kuma:
  api:
```

### In order for the example to work: You have to run kuma first then create your kuma username and password then re-run the compose file.

### Example CURL Script:

---

TOKEN=$(curl -X -L 'POST' -H 'Content-Type: application/x-www-form-urlencoded' --data 'username=admin&password=admin' http://127.0.0.1:8000/login/access-token/ | jq -r ".access_token")

```bash
curl -X GET \
  -H 'Accept: application/json' \
  -H "Authorization: Bearer ${TOKEN}" \
  http://127.0.0.1:8000/monitors/
```

---

## API Documentation

The API provides comprehensive endpoint documentation through interactive Swagger UI. After starting the application:

1. Navigate to `http://localhost:8000/docs`
2. You can test endpoints directly in the UI
3. Authorization is handled through the "Authorize" button at the top

### Common Endpoints

- `POST /login/access-token` - Get authentication token
- `GET /monitors/` - List all monitors
- `POST /monitors/` - Create a new monitor
- `GET /status-page` - Get status page information
- `GET /monitors/beats` - Recent beats of every monitor in one request
- `GET /monitors/traceroutes` - The latest traceroute from this Kuma's network to each monitor's host
- `GET /monitors/{id}/traceroute?fresh=true` - Trace one monitor's host now
- `GET /notifications/`, `GET /notifications/{id}` - Notifications (email, webhook, ...), secrets shown as `********`
- `POST /notifications/` - Add one: `{"name", "type", ...the provider's fields}`; `isDefault` and `applyExisting` are off unless sent
- `PATCH /notifications/{id}`, `DELETE /notifications/{id}`, `POST /notifications/{id}/test` - Change (only the fields sent; `********` keeps the stored secret), delete, send a test message

### Traceroutes

A monitor's checks run from where its Uptime Kuma runs, and so does this API. `GET /monitors/traceroutes` gives, for each monitor with a host (HTTP and keyword monitors' URL host; ping, port, DNS and database monitors' hostname), the latest traceroute from here: each hop's address, round trip and loss, whether it reached the host, and `problem_hop`, the first hop that didn't answer or was more than three times slower than the one before it (and over 50 ms). Silent hops after the last answering one aren't counted, since many hosts drop traceroute probes and still serve.

Traces run in the background, so poll it: each call starts a new trace of every host whose last one is older than `TRACEROUTE_INTERVAL`, and a host never traced yet is `pending` until a later call. Nothing is traced while nobody asks. Results are kept in memory. The image installs `traceroute`, whose UDP probes need no privileges.

For a complete list of endpoints, refer to the Swagger documentation or the endpoint images above.

##  Known Issues

### CORS Issue with HTTPS Enabled

When running Uptime Kuma with the Web API over HTTPS, you may encounter CORS (Cross-Origin Resource Sharing) errors when accessing the API from another application (e.g., frontend apps, Flutter web, etc.).

**Issue Reference:**
https://github.com/MedAziz11/Uptime-Kuma-Web-API/issues/76

**Description:**
Requests from external applications to the API may fail due to missing or misconfigured CORS headers when HTTPS is enabled.

**Workaround / Fix:**

* Ensure proper CORS configuration is added to the Web API server
* Alternatively, use a reverse proxy (e.g., Nginx) to inject correct CORS headers
* A modified version with potential fixes is available here:
  https://github.com/nifetency/Uptime-Kuma-Web-API

**Note:**
This issue typically appears when accessing the API from a different origin (domain/port/protocol).


## Related Projects

- [Uptime Kuma](https://github.com/louislam/uptime-kuma)

---

This repo is forked from [MedAziz11/Uptime-Kuma-Web-API](https://github.com/MedAziz11/Uptime-Kuma-Web-API)
