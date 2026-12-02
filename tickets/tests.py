from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase
from .models import Ticket, Comment

User = get_user_model()


class TicketPermissionsTests(APITestCase):
    def setUp(self):
        self.user1 = User.objects.create_user(username="client1", password="pass12345", role="client")
        self.user2 = User.objects.create_user(username="client2", password="pass12345", role="client")
        self.manager = User.objects.create_user(username="mgr", password="pass12345", role="manager")

        self.t1 = Ticket.objects.create(title="T1", description="Desc 1", author=self.user1, status="new")
        self.t2 = Ticket.objects.create(title="T2", description="Desc 2", author=self.user2, status="in_progress")
        Comment.objects.create(ticket=self.t2, author=self.user2, text="Private comment")

    def test_client_sees_only_own_tickets(self):
        self.client.force_authenticate(user=self.user1)
        res = self.client.get("/api/tickets/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        items = res.data["results"] if isinstance(res.data, dict) and "results" in res.data else res.data
        ids = [item["id"] for item in items]
        self.assertEqual(ids, [self.t1.id])

    def test_manager_sees_all_tickets(self):
        self.client.force_authenticate(user=self.manager)
        res = self.client.get("/api/tickets/")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        items = res.data["results"] if isinstance(res.data, dict) and "results" in res.data else res.data
        self.assertEqual(len(items), 2)

    def test_client_cannot_change_status(self):
        self.client.force_authenticate(user=self.user1)
        res = self.client.patch(f"/api/tickets/{self.t1.id}/", {"status": "resolved"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_client_cannot_edit_non_new_ticket(self):
        self.client.force_authenticate(user=self.user2)
        res = self.client.patch(f"/api/tickets/{self.t2.id}/", {"title": "Hacked"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_manager_can_change_status(self):
        self.client.force_authenticate(user=self.manager)
        res = self.client.patch(f"/api/tickets/{self.t1.id}/", {"status": "in_progress"}, format="json")
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.t1.refresh_from_db()
        self.assertEqual(self.t1.status, "in_progress")

    def test_client_cannot_read_other_ticket_comments(self):
        self.client.force_authenticate(user=self.user1)
        res = self.client.get(f"/api/tickets/{self.t2.id}/comments/")
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)