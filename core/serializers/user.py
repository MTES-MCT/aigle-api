import secrets
from djoser.serializers import UserSerializer as UserSerializerBase
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied

from rest_framework import serializers

from core.serializers.path_validation_progress import PathValidationProgressSerializer

UserModel = get_user_model()


class UserSerializer(UserSerializerBase):
    from core.serializers.user_group import UserUserGroupSerializer

    class Meta(UserSerializerBase.Meta):
        model = UserModel
        fields = [
            "uuid",
            "created_at",
            "updated_at",
            "email",
            "user_role",
            "deleted",
            "is_staff",
            "user_user_groups",
            "feature_flags",
        ]
        # Ce sérialiseur décrit le compte courant : les champs qui portent les
        # privilèges ne doivent jamais être écrivables par leur propre titulaire.
        # UserInputSerializer, réservé à /api/users/, les rouvre explicitement.
        read_only_fields = ["user_role", "is_staff", "deleted"]

    email = serializers.CharField()
    user_user_groups = UserUserGroupSerializer(many=True)
    feature_flags = serializers.SerializerMethodField()

    def get_feature_flags(self, obj):
        from core.services.user import UserService

        return UserService.get_feature_flags(
            user_user_group.user_group for user_user_group in obj.user_user_groups.all()
        )


class UserWithPathValidationSerializer(UserSerializer):
    class Meta(UserSerializer.Meta):
        fields = UserSerializer.Meta.fields + ["path_validation"]

    path_validation = PathValidationProgressSerializer(
        source="path_validation_progress", read_only=True
    )


class UserInputSerializer(UserSerializer):
    from core.serializers.user_group import UserUserGroupInputSerializer

    class Meta(UserSerializer.Meta):
        fields = [
            "email",
            "user_role",
            "deleted",
            "is_staff",
            "password",
            "user_user_groups",
        ]
        # Réouvre ce que UserSerializer.Meta ferme : ici l'écriture est légitime, elle
        # passe par UserService qui valide les droits du demandeur.
        read_only_fields = []

    # Facultatif : sans lui le compte reçoit un mot de passe aléatoire, que personne ne
    # connaît (ProConnect exigé de tous) ; « Mot de passe oublié » en donne un si besoin.
    password = serializers.CharField(write_only=True, required=False)
    user_user_groups = UserUserGroupInputSerializer(many=True)

    def create(self, validated_data):
        from core.services.user import UserService

        user_user_groups = validated_data.pop("user_user_groups", None)
        password = validated_data.pop("password", None) or secrets.token_urlsafe(32)

        try:
            return UserService.create_user(
                email=validated_data["email"],
                password=password,
                user_role=validated_data["user_role"],
                requesting_user=self.context["request"].user,
                user_user_groups=user_user_groups,
                is_staff=validated_data.get("is_staff", False),
            )
        except serializers.ValidationError:
            raise

    def update(self, instance, validated_data):
        from core.services.user import UserService

        user_user_groups = validated_data.pop("user_user_groups", None)
        password = validated_data.pop("password", None)

        try:
            return UserService.update_user(
                user=instance,
                requesting_user=self.context["request"].user,
                email=validated_data.get("email"),
                password=password,
                user_role=validated_data.get("user_role"),
                user_user_groups=user_user_groups,
                **{
                    k: v
                    for k, v in validated_data.items()
                    if k not in ["email", "user_role"]
                },
            )
        except (serializers.ValidationError, PermissionDenied):
            raise
