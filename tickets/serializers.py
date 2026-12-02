from rest_framework import serializers
from .models import Category, Ticket, Comment


class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "name"]


class AuthorShortSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    username = serializers.CharField(read_only=True)
    role = serializers.CharField(read_only=True)


class TicketSerializer(serializers.ModelSerializer):
    author = AuthorShortSerializer(read_only=True)
    category_name = serializers.CharField(source="category.name", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = Ticket
        fields = [
            "id",
            "title",
            "description",
            "status",
            "status_display",
            "category",
            "category_name",
            "author",
            "created_at",
        ]
        read_only_fields = ["id", "status", "status_display", "author", "created_at"]


class TicketUpdateSerializer(serializers.ModelSerializer):
    author = AuthorShortSerializer(read_only=True)
    category_name = serializers.CharField(source="category.name", read_only=True)
    status_display = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = Ticket
        fields = [
            "id",
            "title",
            "description",
            "status",
            "status_display",
            "category",
            "category_name",
            "author",
            "created_at",
        ]
        read_only_fields = ["id", "author", "created_at"]

    def validate(self, attrs):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        instance = self.instance

        if getattr(user, "role", None) != "manager":
            if "status" in attrs:
                raise serializers.ValidationError(
                    {"status": "Только менеджер может изменять статус обращения."}
                )
            if instance is not None and instance.status != "new":
                raise serializers.ValidationError(
                    "Редактировать обращение можно только пока оно имеет статус «новое»."
                )

        return attrs


class CommentSerializer(serializers.ModelSerializer):
    author = AuthorShortSerializer(read_only=True)

    class Meta:
        model = Comment
        fields = ["id", "ticket", "author", "text", "created_at"]
        read_only_fields = ["id", "ticket", "author", "created_at"]