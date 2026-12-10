[docker-compose.yml](https://github.com/user-attachments/files/36157156/docker-compose.yml)
services:
  db:
    image: postgres:16-alpine
    restart: unless-stopped
    environment:
      POSTGRES_DB: ${POSTGRES_DB:-spacehub}
      POSTGRES_USER: ${POSTGRES_USER:-spacehub}
      POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:-change_me_strong_password}
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER:-spacehub} -d ${POSTGRES_DB:-spacehub}"]
      interval: 5s
      timeout: 5s
      retries: 10

  api:
    build: .
    restart: unless-stopped
    ports:
      - "8000:8000"
    env_file:
      - .env
    environment:
      - DATABASE_URL=postgresql://${POSTGRES_USER:-spacehub}:${POSTGRES_PASSWORD:-change_me_strong_password}@db:5432/${POSTGRES_DB:-spacehub}
      - DEMO_MODE=false
      - INIT_DATA_MAX_AGE_SECONDS=86400
    depends_on:
      db:
        condition: service_healthy

  bot:
    build: .
    restart: unless-stopped
    command: ["python3", "bot/bot.py"]
    env_file:
      - .env
    environment:
      - DATABASE_URL=postgresql://${POSTGRES_USER:-spacehub}:${POSTGRES_PASSWORD:-change_me_strong_password}@db:5432/${POSTGRES_DB:-spacehub}
      - DEMO_MODE=false
    depends_on:
      db:
        condition: service_healthy
      api:
        condition: service_started

volumes:
  pgdata:
