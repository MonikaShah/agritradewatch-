"""
Fodder marketplace API for the MandiGo mobile app.

Endpoints (add the URL lines from fodder_urls_snippet.py to the urls.py that
already serves /api/create-produce-api/):

    POST /api/fodder/listings/add/  create a listing; seller = logged-in user
                                    (listing GET stays on the website's fodder_listings_api)
    POST /api/fodder/orders/      place an order on one listing; emails the seller
    GET  /api/fodder/locations/   MahaVillage districts
         ?district=X              tehsils in district X
         ?district=X&tehsil=Y     villages in tehsil Y

Auth: same JWT Bearer token the app already sends to the other /api/ views.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist
from django.core.mail import send_mail
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import FodderListing, FodderOrder, MahaVillage

try:  # use JWT explicitly so the app's Bearer token works even if defaults are session-only
    from rest_framework_simplejwt.authentication import JWTAuthentication

    AUTH_CLASSES = [JWTAuthentication]
except ImportError:  # pragma: no cover
    AUTH_CLASSES = None

logger = logging.getLogger(__name__)
User = get_user_model()


# ---------------------------------------------------------------------------
# Helpers: work whether the model has a ForeignKey `seller` / `buyer`
# (DB column seller_id / buyer_id) or a plain `seller_id` / `buyer_id` field.
# ---------------------------------------------------------------------------
def _has_fk(model, name):
    try:
        return model._meta.get_field(name).is_relation
    except FieldDoesNotExist:
        return False


def _user_kwargs(model, name, user):
    """{'seller': user} for a FK, else {'seller_id': user.pk}."""
    if _has_fk(model, name):
        return {name: user}
    return {f"{name}_id": user.pk}


def _user_of(obj, name):
    """Return the User linked to obj.seller / obj.seller_id, or None."""
    if _has_fk(type(obj), name):
        return getattr(obj, name, None)
    user_id = getattr(obj, f"{name}_id", None)
    if not user_id:
        return None
    return User.objects.filter(pk=user_id).first()


def _display_name(user):
    if not user:
        return ""
    full = (user.get_full_name() or "").strip() if hasattr(user, "get_full_name") else ""
    return full or user.get_username()


def _user_phone(user):
    for attr in ("mobile", "phone", "phone_number", "mobile_number"):
        value = getattr(user, attr, None)
        if value:
            return str(value)
    profile = getattr(user, "profile", None)
    if profile is not None:
        for attr in ("mobile", "phone"):
            value = getattr(profile, attr, None)
            if value:
                return str(value)
    return ""


def _set_if_field(model, kwargs, name, value):
    try:
        model._meta.get_field(name)
        kwargs[name] = value
    except FieldDoesNotExist:
        pass


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------
class FodderListingSerializer(serializers.ModelSerializer):
    seller_name = serializers.SerializerMethodField()
    is_own = serializers.SerializerMethodField()

    class Meta:
        model = FodderListing
        fields = "__all__"
        read_only_fields = (
            "seller", "seller_id", "is_active",
            "created", "created_at", "updated", "updated_at",
        )

    def get_seller_name(self, obj):
        return _display_name(_user_of(obj, "seller"))

    def get_is_own(self, obj):
        request = self.context.get("request")
        if not request or not request.user.is_authenticated:
            return False
        if _has_fk(type(obj), "seller"):
            return obj.seller_id == request.user.pk
        return str(getattr(obj, "seller_id", "")) == str(request.user.pk)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # The app reads seller_id; with a FK DRF names it "seller".
        if "seller_id" not in data and "seller" in data:
            data["seller_id"] = data["seller"]
        return data

    def validate(self, attrs):
        if attrs.get("price") is not None and attrs["price"] <= 0:
            raise serializers.ValidationError({"price": "Price must be greater than 0."})
        if not attrs.get("harvesting_included"):
            attrs["harvesting_cost"] = None
        if not attrs.get("transportation_needed"):
            attrs["transportation_charge_per_km"] = None
        return attrs


class FodderOrderSerializer(serializers.ModelSerializer):
    # buyer_phone is taken from the app (users may not have a phone on file)
    buyer_phone = serializers.CharField(max_length=20, required=False, allow_blank=True)

    class Meta:
        model = FodderOrder
        fields = "__all__"
        read_only_fields = (
            "buyer", "buyer_id", "buyer_name", "buyer_email", "status",
            "created", "created_at", "updated", "updated_at",
        )

    def validate(self, attrs):
        listing = attrs.get("listing")
        request = self.context["request"]
        if listing is None or not listing.is_active:
            raise serializers.ValidationError({"listing": "This fodder listing is no longer available."})
        seller = _user_of(listing, "seller")
        if seller and seller.pk == request.user.pk:
            raise serializers.ValidationError({"listing": "You cannot order your own listing."})

        if listing.price_basis == "acre":
            qty = attrs.get("requested_acres")
            available = listing.sugarcane_area_acres
            field = "requested_acres"
        else:
            qty = attrs.get("requested_tonnes")
            available = listing.expected_tonnes
            field = "requested_tonnes"
        if qty is None or qty <= 0:
            raise serializers.ValidationError({field: "Please enter a quantity greater than 0."})
        if available and qty > available:
            raise serializers.ValidationError({field: f"Only {available} available."})

        if not listing.harvesting_included:
            attrs["harvesting_required"] = False
        if not listing.transportation_needed:
            attrs["transportation_required"] = False
        return attrs


# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------
def _yes_no(value):
    return "Yes" if value else "No"


def send_order_emails(order):
    """Email the seller (and a copy to the buyer). Returns True if the seller mail went out."""
    listing = order.listing
    seller = _user_of(listing, "seller")
    seller_email = getattr(seller, "email", "") if seller else ""
    unit = "acres" if listing.price_basis == "acre" else "tonnes"
    qty = order.requested_acres if listing.price_basis == "acre" else order.requested_tonnes
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None)

    destination = ", ".join(
        str(p) for p in (
            order.destination_village, order.destination_tehsil,
            order.destination_district, order.destination_state,
        ) if p
    )
    lines = [
        f"Fodder: {listing.crop_name}" + (f" ({listing.variety})" if listing.variety else ""),
        f"Listing location: {listing.village}, {listing.tehsil}, {listing.district}",
        f"Quantity requested: {qty} {unit}",
        f"Your price: Rs {listing.price} per {listing.price_basis}",
        f"Harvesting needed: {_yes_no(order.harvesting_required)}",
        f"Transport needed: {_yes_no(order.transportation_required)}",
        f"Deliver to: {destination}",
        "",
        f"Buyer: {order.buyer_name}",
        f"Phone: {order.buyer_phone or '-'}",
        f"Email: {order.buyer_email or '-'}",
    ]
    if order.buyer_message:
        lines += ["", "Message from buyer:", order.buyer_message]

    sent = False
    if seller_email:
        try:
            send_mail(
                subject=f"MandiGo: new fodder order for {listing.crop_name} (Order #{order.pk})",
                message=(
                    f"Namaste {_display_name(seller)},\n\n"
                    "You have received a new order for your fodder on MandiGo.\n\n"
                    + "\n".join(lines)
                    + "\n\nPlease contact the buyer to confirm price, harvesting and transport.\n\n"
                    "- Team MandiGo"
                ),
                from_email=from_email,
                recipient_list=[seller_email],
                fail_silently=False,
            )
            sent = True
        except Exception:  # never lose the order because of mail problems
            logger.exception("Fodder order %s: failed to email seller", order.pk)
    else:
        logger.warning("Fodder order %s: seller has no email address", order.pk)

    if order.buyer_email:
        try:
            send_mail(
                subject=f"MandiGo: your fodder order #{order.pk} was sent to the farmer",
                message=(
                    f"Namaste {order.buyer_name},\n\n"
                    "Your fodder order has been sent to the farmer. They will contact you soon.\n\n"
                    + "\n".join(lines[:7])
                    + "\n\n- Team MandiGo"
                ),
                from_email=from_email,
                recipient_list=[order.buyer_email],
                fail_silently=True,
            )
        except Exception:
            logger.exception("Fodder order %s: failed to email buyer", order.pk)
    return sent


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------
class _AuthMixin:
    permission_classes = [IsAuthenticated]
    if AUTH_CLASSES:
        authentication_classes = AUTH_CLASSES


class FodderListingCreateAPIView(_AuthMixin, APIView):
    def post(self, request):
        serializer = FodderListingSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        listing = serializer.save(is_active=True, **_user_kwargs(FodderListing, "seller", request.user))
        return Response(
            FodderListingSerializer(listing, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


class FodderOrderAPIView(_AuthMixin, APIView):
    def post(self, request):
        serializer = FodderOrderSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        user = request.user

        extra = _user_kwargs(FodderOrder, "buyer", user)
        extra["buyer_name"] = _display_name(user)
        extra["buyer_email"] = getattr(user, "email", "") or ""
        phone = serializer.validated_data.pop("buyer_phone", "") or _user_phone(user)
        _set_if_field(FodderOrder, extra, "buyer_phone", phone)
        _set_if_field(FodderOrder, extra, "status", "pending")

        order = serializer.save(**extra)
        email_sent = send_order_emails(order)

        data = FodderOrderSerializer(order, context={"request": request}).data
        data["email_sent"] = email_sent
        return Response(data, status=status.HTTP_201_CREATED)


class MahaLocationAPIView(_AuthMixin, APIView):
    def get(self, request):
        district = request.query_params.get("district")
        tehsil = request.query_params.get("tehsil")
        qs = MahaVillage.objects.all()
        if district and tehsil:
            field = "village"
            qs = qs.filter(district__iexact=district, tehsil__iexact=tehsil)
        elif district:
            field = "tehsil"
            qs = qs.filter(district__iexact=district)
        else:
            field = "district"
        values = (
            qs.exclude(**{f"{field}__isnull": True})
            .exclude(**{field: ""})
            .order_by(field)
            .values_list(field, flat=True)
            .distinct()
        )
        return Response(list(values))
