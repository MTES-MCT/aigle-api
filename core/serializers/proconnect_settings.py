from rest_framework import serializers


class ProConnectSettingsSerializer(serializers.Serializer):
    required_for_all_users = serializers.BooleanField(read_only=True)
    # ProConnect configuré sur ce serveur : sans quoi personne n'y est obligé.
    enabled = serializers.BooleanField(read_only=True)
    configuration_problem = serializers.CharField(read_only=True, allow_null=True)
    super_admin_emails_count = serializers.IntegerField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True, allow_null=True)


class ProConnectSettingsInputSerializer(serializers.Serializer):
    required_for_all_users = serializers.BooleanField()
