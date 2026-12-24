from rest_framework import serializers
from rest_framework.validators import UniqueTogetherValidator

from apps.properties.models import Property, PropDetail


class PropertySerializer(serializers.ModelSerializer):
	# Blank clears the cover image; the UI then shows the asset's initial
	cover_image = serializers.CharField(max_length=255, required=False, allow_blank=True)

	class Meta:
		model = Property
		fields = ('id', 'name', 'price', 'description', 'cover_image', 'is_active')


class PropDetailSerializer(serializers.ModelSerializer):
	class Meta:
		model = PropDetail
		fields = ('id', 'title', 'amount', 'type')
		validators = [
			UniqueTogetherValidator(
				queryset=PropDetail.objects.all(), fields=['title', 'amount', 'type'],
				message="Invalid input prop detail"
			)
		]
