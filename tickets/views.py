import os
import time
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import viewsets, generics, permissions, status, serializers
from rest_framework.decorators import action
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied, ValidationError
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter
from drf_spectacular.utils import extend_schema
from google import genai

from .models import Category, Ticket, Comment
from .serializers import (
    CategorySerializer,
    TicketSerializer,
    TicketUpdateSerializer,
    CommentSerializer,
)
from .permissions import IsSupportManagerOrOwner

User = get_user_model()
MAX_TICKETS_PER_USER = 5
ONLINE_WINDOW_SECONDS = 120
MAX_PING_DELTA_SECONDS = 60

_FALLBACK_SUBSCRIPTIONS = {}
_FALLBACK_UNIQUE_DEVICES = set()
_FALLBACK_UNIQUE_USERS = set()
_FALLBACK_ONLINE_LAST_SEEN = {}
_FALLBACK_ONLINE_SECONDS = {}
_FALLBACK_TICKET_LIKES = {}

READY_ANSWERS = {
    "ticket_guide": (
        "Как правильно оформить тикет:\n"
        "1. Заголовок — коротко и по делу (например: «Ошибка 500 при сохранении формы»).\n"
        "2. Категория — выберите подходящую категорию из списка.\n"
        "3. Описание:\n"
        "   • Что делали (шаги воспроизведения);\n"
        "   • Что ожидали увидеть;\n"
        "   • Что произошло на самом деле (текст или код ошибки)."
    ),
    "statuses": (
        "Статусы обращений в Support Desk:\n"
        "• Новое (new) — обращение создано и ждёт специалиста (на этом этапе его можно удалить).\n"
        "• В работе (in_progress) — специалист уже занимается вашей задачей.\n"
        "• Решено (resolved) — проблема закрыта; если остались вопросы, напишите комментарий."
    ),
    "error_help": (
        "Как быстро разобраться с ошибкой:\n"
        "1. Обновите страницу (Ctrl + F5) и проверьте, повторяется ли сбой.\n"
        "2. Посмотрите код и текст ошибки (400, 401, 403, 404, 500, 503).\n"
        "3. Если проблема со входом или доступом — обновите сессию или войдите заново.\n"
        "4. Опишите шаги в тикете, если сбой не проходит."
    ),
    "payment": (
        "По вопросам оплаты:\n"
        "• Проверьте лимиты карты и статус операции в банковском приложении.\n"
        "• Если списание прошло, но доступ или услуга не активировались — создайте тикет "
        "и укажите дату, время и сумму платежа."
    ),
    "login": (
        "По вопросам входа и аккаунта:\n"
        "• Проверьте правильность логина и пароля.\n"
        "• Если сессия истекла (ошибка 401) — выйдите и войдите заново.\n"
        "• Если доступа всё равно нет (ошибка 403) — напишите в тикет, на каком шаге это происходит."
    ),
    "help": (
        "Я — Джарвис, ассистент Support Desk. Помогаю с частыми вопросами:\n"
        "• Оформить тикет — подскажу структуру обращения.\n"
        "• Статусы тикетов — объясню значения статусов.\n"
        "• Разобрать ошибку — дам чек-лист проверки.\n"
        "• Оплата и вход — подскажу базовые шаги."
    ),
}


def _is_manager(user) -> bool:
    return getattr(user, "role", None) == "manager"


def _match_ready_answer(text: str, user=None) -> str | None:
    q = (text or "").strip().lower()
    if not q:
        return None

    if any(k in q for k in ["мои тикет", "мои обращен", "какие тикет", "список тикет"]) and user is not None:
        tickets = list(Ticket.objects.filter(author=user).order_by("-id")[:5])
        if not tickets:
            return "У вас пока нет созданных обращений. Нажмите «+ Новый», чтобы создать первое."
        lines = [f"• #{t.id} — {t.title} ({t.get_status_display()})" for t in tickets]
        return "Ваши последние обращения:\n" + "\n".join(lines)

    if any(k in q for k in ["/help", "помощ", "что умеешь", "кто ты", "джарвис"]):
        return READY_ANSWERS["help"]

    if any(k in q for k in ["оформить тикет", "создать тикет", "обращен", "баг", "описать проблем"]):
        return READY_ANSWERS["ticket_guide"]

    if any(k in q for k in ["статус", "новое", "в работе", "решено", "закрыто"]):
        return READY_ANSWERS["statuses"]

    if any(k in q for k in ["оплат", "карт", "списан", "деньг", "платёж", "платеж"]):
        return READY_ANSWERS["payment"]

    if any(k in q for k in ["вход", "парол", "логин", "токен", "аккаунт", "401", "403"]):
        return READY_ANSWERS["login"]

    if any(k in q for k in ["ошибк", "503", "500", "404", "400", "не работает", "сбой", "завис"]):
        return READY_ANSWERS["error_help"]

    return None


def _get_gemini_api_key() -> str:
    return (getattr(settings, "GEMINI_API_KEY", None) or os.getenv("GEMINI_API_KEY") or "").strip()


def _get_gemini_model() -> str:
    return (getattr(settings, "GEMINI_MODEL", None) or os.getenv("GEMINI_MODEL") or "gemini-3.8-flash").strip()


def ask_gemini(prompt: str, fallback_text: str = "", user=None) -> str:
    source_text = fallback_text or prompt

    instant_reply = _match_ready_answer(source_text, user=user)
    if instant_reply:
        return instant_reply

    api_key = _get_gemini_api_key()
    if not api_key:
        return READY_ANSWERS["help"]

    client = genai.Client(api_key=api_key)
    model_name = _get_gemini_model()

    for attempt in range(2):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
            )
            text = (response.text or "").strip()
            if text:
                return text
        except Exception as exc:
            err_str = str(exc)
            if ("503" in err_str or "UNAVAILABLE" in err_str) and attempt == 0:
                time.sleep(0.25)
                continue
            break

    return READY_ANSWERS["help"]


def _get_subscriptions_for(user_id: int) -> set[int]:
    return _FALLBACK_SUBSCRIPTIONS.setdefault(user_id, set())


def _get_ticket_likes_set(ticket_id: int) -> set[int]:
    return _FALLBACK_TICKET_LIKES.setdefault(ticket_id, set())


def _record_activity(user_id: int, now_ts: float) -> None:
    prev_ts = _FALLBACK_ONLINE_LAST_SEEN.get(user_id)
    if prev_ts is not None:
        delta = now_ts - prev_ts
        if 0 < delta <= MAX_PING_DELTA_SECONDS:
            _FALLBACK_ONLINE_SECONDS[user_id] = _FALLBACK_ONLINE_SECONDS.get(user_id, 0.0) + delta
    else:
        _FALLBACK_ONLINE_SECONDS.setdefault(user_id, 5.0)
    _FALLBACK_ONLINE_LAST_SEEN[user_id] = now_ts
    _FALLBACK_UNIQUE_USERS.add(user_id)


def _format_duration(seconds_val: float) -> str:
    total = max(0, int(seconds_val))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours > 0:
        return f"{hours} ч {mins} мин"
    if mins > 0:
        return f"{mins} мин {secs} сек"
    return f"{secs} сек"


def _presence_snapshot(now_ts: float) -> dict:
    active_user_ids = {
        uid for uid, seen_ts in _FALLBACK_ONLINE_LAST_SEEN.items()
        if (now_ts - seen_ts) <= ONLINE_WINDOW_SECONDS
    }
    return {
        "online_users_count": len(active_user_ids),
        "total_unique_users_count": len(_FALLBACK_UNIQUE_USERS),
        "total_unique_devices_count": len(_FALLBACK_UNIQUE_DEVICES),
    }


def _build_leaderboards() -> dict:
    users_by_id = {u.id: u.username for u in User.objects.all()}

    followers_map = {uid: 0 for uid in users_by_id}
    for _subscriber_id, targets in _FALLBACK_SUBSCRIPTIONS.items():
        for target_id in targets:
            followers_map[target_id] = followers_map.get(target_id, 0) + 1

    top_subscriptions = [
        {
            "rank": idx + 1,
            "user_id": uid,
            "username": users_by_id.get(uid, f"user_{uid}"),
            "count": cnt,
            "label": f"{cnt} подп.",
        }
        for idx, (uid, cnt) in enumerate(
            sorted(followers_map.items(), key=lambda item: (-item[1], users_by_id.get(item[0], "")))[:3]
        )
    ]

    likes_by_author = {uid: 0 for uid in users_by_id}
    for ticket in Ticket.objects.select_related("author").all():
        author_id = ticket.author_id
        if hasattr(ticket, "likes"):
            t_likes = ticket.likes.count()
        else:
            t_likes = len(_get_ticket_likes_set(ticket.id))
        likes_by_author[author_id] = likes_by_author.get(author_id, 0) + t_likes

    top_likes = [
        {
            "rank": idx + 1,
            "user_id": uid,
            "username": users_by_id.get(uid, f"user_{uid}"),
            "count": cnt,
            "label": f"{cnt} лайков",
        }
        for idx, (uid, cnt) in enumerate(
            sorted(likes_by_author.items(), key=lambda item: (-item[1], users_by_id.get(item[0], "")))[:3]
        )
    ]

    online_time_map = {uid: _FALLBACK_ONLINE_SECONDS.get(uid, 0.0) for uid in users_by_id}
    top_online_time = [
        {
            "rank": idx + 1,
            "user_id": uid,
            "username": users_by_id.get(uid, f"user_{uid}"),
            "seconds": round(sec, 1),
            "label": _format_duration(sec),
        }
        for idx, (uid, sec) in enumerate(
            sorted(online_time_map.items(), key=lambda item: (-item[1], users_by_id.get(item[0], "")))[:3]
        )
    ]

    return {
        "subscriptions": top_subscriptions,
        "likes": top_likes,
        "online_time": top_online_time,
    }


class TicketAIAssistInputSerializer(serializers.Serializer):
    question = serializers.CharField(required=False, allow_blank=True)


class AIChatInputSerializer(serializers.Serializer):
    message = serializers.CharField(required=True)


class AIReplyOutputSerializer(serializers.Serializer):
    reply = serializers.CharField()


class CategoryListView(generics.ListAPIView):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer
    permission_classes = [permissions.AllowAny]


class TicketViewSet(viewsets.ModelViewSet):
    permission_classes = [permissions.IsAuthenticated, IsSupportManagerOrOwner]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields = ["status", "category"]
    search_fields = ["title", "description", "author__username"]
    ordering_fields = ["created_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not self.request.user.is_authenticated:
            return Ticket.objects.none()

        user = self.request.user
        if _is_manager(user):
            qs = Ticket.objects.all().order_by("-created_at", "-id")
        else:
            qs = Ticket.objects.filter(author=user).order_by("-created_at", "-id")

        author_id = self.request.query_params.get("author")
        date_str = self.request.query_params.get("date")
        period = self.request.query_params.get("period")

        if author_id and _is_manager(user):
            qs = qs.filter(author_id=author_id)

        now = timezone.localtime(timezone.now())
        today = now.date()

        if date_str:
            qs = qs.filter(created_at__date=date_str)
        elif period == "today":
            qs = qs.filter(created_at__date=today)

        return qs

    def get_serializer_class(self):
        if self.action in ["update", "partial_update"]:
            return TicketUpdateSerializer
        return TicketSerializer

    def perform_create(self, serializer):
        existing_count = Ticket.objects.filter(author=self.request.user).count()
        if existing_count >= MAX_TICKETS_PER_USER:
            raise ValidationError(
                f"Достигнут лимит: один пользователь может создать не более {MAX_TICKETS_PER_USER} тикетов."
            )
        serializer.save(author=self.request.user)

    def perform_destroy(self, instance):
        user = self.request.user
        if not _is_manager(user) and instance.status != "new":
            raise PermissionDenied("Можно удалять обращения только со статусом «новое».")
        instance.delete()

    @action(detail=True, methods=["post"], url_path="like")
    def toggle_like(self, request, pk=None):
        ticket = self.get_object()
        if hasattr(ticket, "likes"):
            if ticket.likes.filter(id=request.user.id).exists():
                ticket.likes.remove(request.user)
                liked = False
            else:
                ticket.likes.add(request.user)
                liked = True
            count = ticket.likes.count()
        else:
            likes_set = _get_ticket_likes_set(ticket.id)
            if request.user.id in likes_set:
                likes_set.remove(request.user.id)
                liked = False
            else:
                likes_set.add(request.user.id)
                liked = True
            count = len(likes_set)

        return Response(
            {"liked": liked, "likes_count": count},
            status=status.HTTP_200_OK,
        )


class DeveloperSearchView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        q = (request.query_params.get("q") or "").strip()
        users_qs = User.objects.all()
        if q:
            users_qs = users_qs.filter(
                Q(username__icontains=q) | Q(email__icontains=q)
            )
        my_subs = _get_subscriptions_for(request.user.id)
        data = []
        for u in users_qs.order_by("username")[:30]:
            u_tickets = Ticket.objects.filter(author=u).order_by("-created_at", "-id")
            data.append({
                "id": u.id,
                "username": u.username,
                "role": getattr(u, "role", "client"),
                "tickets_count": u_tickets.count(),
                "is_subscribed": u.id in my_subs,
                "tickets": [
                    {
                        "id": t.id,
                        "title": t.title,
                        "status": t.status,
                        "created_at": t.created_at,
                    }
                    for t in u_tickets[:10]
                ],
            })
        return Response({"results": data}, status=status.HTTP_200_OK)


class SubscribeToggleView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, user_id):
        target = get_object_or_404(User, id=user_id)
        if target.id == request.user.id:
            return Response(
                {"error": "Нельзя подписаться на самого себя."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        subs = _get_subscriptions_for(request.user.id)
        if target.id in subs:
            subs.remove(target.id)
            subscribed = False
        else:
            subs.add(target.id)
            subscribed = True

        followers_count = sum(
            1 for uid, targets in _FALLBACK_SUBSCRIPTIONS.items() if target.id in targets
        )
        return Response(
            {
                "user_id": target.id,
                "username": target.username,
                "subscribed": subscribed,
                "followers_count": followers_count,
            },
            status=status.HTTP_200_OK,
        )


class UniqueDeviceTrackView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        device_id = (request.data.get("device_id") or "").strip()
        if not device_id:
            return Response(
                {"error": "Поле device_id обязательно."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        now_ts = time.time()
        user_id = request.user.id
        is_new_user = user_id not in _FALLBACK_UNIQUE_USERS
        _FALLBACK_UNIQUE_DEVICES.add(f"{user_id}:{device_id}")
        _record_activity(user_id, now_ts)

        snap = _presence_snapshot(now_ts)
        return Response(
            {
                "is_new_user": is_new_user,
                **snap,
            },
            status=status.HTTP_200_OK,
        )

    def get(self, request):
        now_ts = time.time()
        _record_activity(request.user.id, now_ts)
        return Response(_presence_snapshot(now_ts), status=status.HTTP_200_OK)


class LeaderboardsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        _record_activity(request.user.id, time.time())
        return Response(_build_leaderboards(), status=status.HTTP_200_OK)


class CommentViewSet(viewsets.ModelViewSet):
    serializer_class = CommentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def _get_allowed_ticket(self):
        ticket_id = self.kwargs.get("ticket_id")
        ticket = get_object_or_404(Ticket, id=ticket_id)
        user = self.request.user
        if not _is_manager(user) and ticket.author != user:
            raise PermissionDenied("Нет доступа к комментариям этого обращения.")
        return ticket

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not self.request.user.is_authenticated:
            return Comment.objects.none()
        ticket = self._get_allowed_ticket()
        return Comment.objects.filter(ticket=ticket).order_by("created_at")

    def perform_create(self, serializer):
        ticket = self._get_allowed_ticket()
        serializer.save(author=self.request.user, ticket=ticket)


class TicketAIAssistView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=TicketAIAssistInputSerializer,
        responses={200: AIReplyOutputSerializer},
    )
    def post(self, request, ticket_id):
        ticket = get_object_or_404(Ticket, id=ticket_id)
        user = request.user

        if not _is_manager(user) and ticket.author != user:
            raise PermissionDenied("Нет доступа к этому обращению.")

        user_question = (request.data.get("question") or "").strip()
        instant_reply = _match_ready_answer(user_question or ticket.title, user=user)
        if instant_reply:
            return Response({"reply": instant_reply}, status=status.HTTP_200_OK)

        comments = Comment.objects.filter(ticket=ticket).order_by("created_at")
        comments_text = (
            "\n".join([f"- {c.author.username}: {c.text}" for c in comments])
            or "Комментариев пока нет."
        )

        if _is_manager(user):
            role_instruction = (
                "Ты — Джарвис, умный ИИ-помощник менеджера техподдержки. "
                "Проанализируй тикет, определи суть проблемы и предложи вежливый, чёткий вариант ответа клиенту."
            )
        else:
            role_instruction = (
                "Ты — Джарвис, умный ИИ-помощник службы поддержки. "
                "Помоги пользователю решить его проблему по шагам на основе описания тикета."
            )

        prompt = (
            f"{role_instruction}\n\n"
            f"Заголовок тикета: {ticket.title}\n"
            f"Статус: {ticket.status}\n"
            f"Описание: {ticket.description}\n"
            f"История комментариев:\n{comments_text}\n"
        )
        if user_question:
            prompt += f"\nДополнительный вопрос: {user_question}"

        answer = ask_gemini(prompt, fallback_text=user_question or ticket.title, user=user)
        return Response({"reply": answer}, status=status.HTTP_200_OK)


class AIChatView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=AIChatInputSerializer,
        responses={200: AIReplyOutputSerializer},
    )
    def post(self, request):
        message = (request.data.get("message") or "").strip()
        if not message:
            return Response(
                {"error": "Поле message обязательно."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        instant_reply = _match_ready_answer(message, user=request.user)
        if instant_reply:
            return Response({"reply": instant_reply}, status=status.HTTP_200_OK)

        user_tickets = Ticket.objects.filter(author=request.user).order_by("-id")[:5]
        tickets_summary = (
            "\n".join([f"- #{t.id} [{t.status}]: {t.title}" for t in user_tickets])
            or "Обращений пока нет."
        )

        prompt = (
            "Ты — Джарвис, ассистент системы Support Desk. "
            "Отвечай кратко, понятно и по делу на русском языке.\n\n"
            f"Тикеты пользователя ({request.user.username}):\n{tickets_summary}\n\n"
            f"Сообщение пользователя: {message}"
        )

        answer = ask_gemini(prompt, fallback_text=message, user=request.user)
        return Response({"reply": answer}, status=status.HTTP_200_OK)