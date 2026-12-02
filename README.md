# Support Desk AI (Jarvis)

Веб-приложение службы технической поддержки на базе Django REST Framework, PostgreSQL и ИИ-ассистента (Google Gemini).

## Ссылки на проект и документацию
- **Задеплоенное приложение (Render):** https://support-desk-lncm.onrender.com/
- **Swagger UI:** https://support-desk-lncm.onrender.com/api/docs/
- **OpenAPI Schema:** https://support-desk-lncm.onrender.com/api/schema/

## Переменные окружения (`.env`)
- `SECRET_KEY` — секретный ключ Django
- `DEBUG` — режим отладки (`True` локально, `False` на Render)
- `DATABASE_URL` — строка подключения к PostgreSQL
- `GEMINI_API_KEY` — API-ключ Google Gemini
- `GEMINI_MODEL` — модель Gemini

## Локальный запуск
1. Клонируйте репозиторий:
   ```bash
   git clone [https://github.com/azim1234098765-lgtm/support_desk.git](https://github.com/azim1234098765-lgtm/support_desk.git)
   cd support_desk