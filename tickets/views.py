from django.conf import settings
from django.shortcuts import get_object_or_404
from rest_framework import viewsets, generics, permissions, status, serializers
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.exceptions import PermissionDenied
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


def _local_fallback_reply(prompt: str) -> str:
    lower = prompt.lower()

    if "who are you" in lower or "кто ты" in lower or "джарвис" in lower:
        return (
            "Я — Джарвис, встроенный ИИ-ассистент системы Support Desk. "
            "Помогаю оформлять обращения, разбирать ошибки и подсказывать решения по тикетам."
        )

    if "заголовок тикета:" in lower:
        title_line = next(
            (line for line in prompt.splitlines() if line.startswith("Заголовок тикета:")),
            "",
        )
        title = title_line.replace("Заголовок тикета:", "").strip()
        if "менеджер" in lower or "оператор" in lower:
            return (
                f"Анализ обращения «{title or 'без названия'}»:\n"
                "1. Уточните у клиента шаги воспроизведения и при необходимости скриншот/сообщение об ошибке.\n"
                "2. Переведите статус тикета в «В работе», если начали проверку.\n"
                "3. Предложите пошаговое решение и уточните, помогло ли оно."
            )
        return (
            f"Рекомендации по обращению «{title or 'без названия'}»:\n"
            "1. Проверьте, повторяется ли проблема после обновления страницы или перезапуска.\n"
            "2. Уточните в комментариях детали окружения и точный текст ошибки.\n"
            "3. Если вопрос требует проверки аккаунта — дождитесь ответа специалиста поддержки."
        )

    if any(word in lower for word in ["оплат", "карт", "списан", "деньг", "платёж", "платеж"]):
        return (
            "По вопросам оплаты проверьте лимиты карты и статус транзакции в банке. "
            "Если списание прошло, но услуга не активировалась — создайте тикет с указанием времени платежа и суммы."
        )

    if any(word in lower for word in ["вход", "парол", "логин", "токен", "аккаунт", "401"]):
        return (
            "При проблемах со входом проверьте правильность логина и пароля или обновите сессию. "
            "Если ошибка повторяется — опишите её в тикете, чтобы поддержка проверила учётную запись."
        )

    return (
        "Принял ваш запрос. Опишите по возможности: что именно произошло, какой был ожидаемый результат "
        "и какие шаги уже пробовали — так я смогу дать более точную подсказку."
    )


def ask_gemini(prompt: str) -> str:
    if not settings.GEMINI_API_KEY:
        return _local_fallback_reply(prompt)

    try:
        client = genai.Client(api_key=settings.GEMINI_API_KEY)
        response = client.models.generate_content(
            model="gemini-3.8-flash",
            contents=prompt,
        )
        if response.text and response.text.strip():
            return response.text.strip()
    except Exception:
        pass

    return _local_fallback_reply(prompt)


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
    search_fields = ["title", "description"]
    ordering_fields = ["created_at"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not self.request.user.is_authenticated:
            return Ticket.objects.none()
        user = self.request.user
        if user.role == "support_manager":
            return Ticket.objects.all()
        return Ticket.objects.filter(author=user)

    def get_serializer_class(self):
        if self.action in ["update", "partial_update"]:
            return TicketUpdateSerializer
        return TicketSerializer

    def perform_create(self, serializer):
        serializer.save(author=self.request.user)

    def perform_destroy(self, instance):
        user = self.request.user
        if user.role != "support_manager" and instance.status != "new":
            raise PermissionDenied("Можно удалять обращения только со статусом «новое».")
        instance.delete()


class CommentViewSet(viewsets.ModelViewSet):
    serializer_class = CommentSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False) or not self.request.user.is_authenticated:
            return Comment.objects.none()
        ticket_id = self.kwargs.get("ticket_id")
        return Comment.objects.filter(ticket_id=ticket_id)

    def perform_create(self, serializer):
        ticket_id = self.kwargs.get("ticket_id")
        ticket = get_object_or_404(Ticket, id=ticket_id)

        user = self.request.user
        if user.role != "support_manager" and ticket.author != user:
            raise PermissionDenied("Нет доступа к этому обращению.")

        serializer.save(author=user, ticket=ticket)


class TicketAIAssistView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=TicketAIAssistInputSerializer,
        responses={200: AIReplyOutputSerializer},
    )
    def post(self, request, ticket_id):
        ticket = get_object_or_404(Ticket, id=ticket_id)
        user = request.user

        if user.role != "support_manager" and ticket.author != user:
            raise PermissionDenied("Нет доступа к этому обращению.")

        comments = Comment.objects.filter(ticket=ticket).order_by("created_at")
        comments_text = (
            "\n".join([f"- {c.author.username}: {c.text}" for c in comments])
            or "Комментариев пока нет."
        )

        user_question = request.data.get("question", "")

        if user.role == "support_manager":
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

        answer = ask_gemini(prompt)
        return Response({"reply": answer}, status=status.HTTP_200_OK)


class AIChatView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    @extend_schema(
        request=AIChatInputSerializer,
        responses={200: AIReplyOutputSerializer},
    )
    def post(self, request):
        message = request.data.get("message", "").strip()
        if not message:
            return Response(
                {"error": "Поле message обязательно."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        prompt = (
            "Ты — Джарвис, встроенный ИИ-ассистент системы Support Desk. "
            "Отвечай кратко, дружелюбно и по делу на русском языке. "
            "Помогай пользователям формулировать обращения в техподдержку и решать типовые задачи.\n\n"
            f"Сообщение пользователя: {message}"
        )

        answer = ask_gemini(prompt)
        return Response({"reply": answer}, status=status.HTTP_200_OK)