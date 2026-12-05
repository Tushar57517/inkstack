from django.apps import AppConfig


class SocialConfig(AppConfig):
    name = 'social'

    def ready(self) -> None:
        import social.signals
