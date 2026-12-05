from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from account.models import UserProfile

User = get_user_model()


class AuthenticationAndProfileTests(APITestCase):
    def setUp(self):
        self.register_url = reverse("user-register")
        self.token_url = reverse("token_obtain_pair")
        self.refresh_url = reverse("token_refresh")
        self.blacklist_url = reverse("token_blacklist")
        self.own_profile_url = reverse("own-profile")
        self.user_payload = {
            "username": "alice",
            "email": "alice@example.com",
            "password": "StrongPassword123!",
        }

    def test_registration_succeeds_hashes_password_and_creates_profile(self):
        response = self.client.post(self.register_url, self.user_payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertNotIn("password", response.data)

        user = User.objects.get(username="alice")
        self.assertNotEqual(user.password, self.user_payload["password"])
        self.assertTrue(user.check_password(self.user_payload["password"]))
        self.assertTrue(UserProfile.objects.filter(user=user).exists())

    def test_duplicate_username_is_rejected(self):
        self.client.post(self.register_url, self.user_payload, format="json")
        duplicate_payload = {
            "username": "alice",
            "email": "alice2@example.com",
            "password": "StrongPassword123!",
        }
        response = self.client.post(self.register_url, duplicate_payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_jwt_obtain_refresh_and_blacklist_lifecycle(self):
        self.client.post(self.register_url, self.user_payload, format="json")

        token_res = self.client.post(
            self.token_url,
            {"username": "alice", "password": "StrongPassword123!"},
            format="json",
        )
        self.assertEqual(token_res.status_code, status.HTTP_200_OK)
        access = token_res.data["access"]
        refresh = token_res.data["refresh"]

        # Access protected endpoint
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
        profile_res = self.client.get(self.own_profile_url)
        self.assertEqual(profile_res.status_code, status.HTTP_200_OK)
        self.assertEqual(profile_res.data["username"], "alice")

        # Refresh works before blacklisting
        refresh_res = self.client.post(
            self.refresh_url,
            {"refresh": refresh},
            format="json",
        )
        self.assertEqual(refresh_res.status_code, status.HTTP_200_OK)

        # Blacklist refresh token
        blacklist_res = self.client.post(
            self.blacklist_url,
            {"refresh": refresh},
            format="json",
        )
        self.assertEqual(blacklist_res.status_code, status.HTTP_200_OK)

        # Reusing blacklisted token fails
        reuse_res = self.client.post(
            self.refresh_url,
            {"refresh": refresh},
            format="json",
        )
        self.assertEqual(reuse_res.status_code, status.HTTP_401_UNAUTHORIZED)