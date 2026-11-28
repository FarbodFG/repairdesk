import re

from django.shortcuts import get_object_or_404
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache

from rest_framework.generics import ListAPIView
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework import status

from rest_framework_simplejwt.authentication import JWTAuthentication

from utils.permissions import (
    CanUpdateRepairOrder, HasActiveWorkspace, IsManagerOrReceptionist, has_active_workspace,
)
from accounts.models import User
from notifications.services import (
    create_repair_notification,
    schedule_notification_dispatch,
)
from notifications.templates import (
    REPAIR_READY,
    REPAIR_WAITING_FOR_PARTS,
)

from .serializer import (
    RepairOrderSerializer,
    RepairOrderUpdateSerializer,
    RepairStatusHistorySerializer,
    PublicRepairTrackingSerializer,
    UnassignedRepairSerializer,
    eligible_repair_assignees,
)
from .models import RepairOrder, RepairStatusHistory
from .pagination import RepairOrderPagination
from .scopes import UNASSIGNED_ACTIVE_REPAIRS, repair_scopes


class RepairAssigneeListView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated, IsManagerOrReceptionist]

    def get(self, request):
        assignees = eligible_repair_assignees(request.user).order_by('username', 'pk')
        return Response(list(assignees.values('id', 'username')))


class UnassignedRepairListView(ListAPIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated, HasActiveWorkspace]
    serializer_class = UnassignedRepairSerializer
    pagination_class = RepairOrderPagination

    def get_queryset(self):
        return (
            RepairOrder.objects.filter(
                UNASSIGNED_ACTIVE_REPAIRS, repair_shop_id=self.request.user.repair_shop_id,
            )
            .select_related('device__device_model__brand')
            .order_by('-created_at', '-pk')
        )


class ClaimRepairView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated, HasActiveWorkspace]

    def post(self, request, repair_order_id):
        order = RepairOrder.objects.filter(
            pk=repair_order_id, repair_shop_id=request.user.repair_shop_id,
        )
        # The condition and update run in one statement, so only one claimant wins.
        claimed = order.filter(UNASSIGNED_ACTIVE_REPAIRS).update(
            assigned_technician_id=request.user.pk, updated_at=timezone.now(),
        )
        if claimed:
            return Response(status=status.HTTP_204_NO_CONTENT)

        current = get_object_or_404(order.values('assigned_technician_id'))
        if current['assigned_technician_id'] == request.user.pk:
            return Response(status=status.HTTP_204_NO_CONTENT)
        return Response(
            {'detail': 'این سفارش دیگر قابل پذیرش نیست.'}, status=status.HTTP_409_CONFLICT,
        )


@method_decorator(never_cache, name='dispatch')
class RepairOrderListCreateView(APIView):
    authentication_classes = [JWTAuthentication]

    def get_permissions(self):
        if self.request.method in ['POST']:
            permission_classes = [IsAuthenticated, IsManagerOrReceptionist]
        else:
            permission_classes = [AllowAny]

        return [permission() for permission in permission_classes]

    def get(self, request):
        if request.user.is_authenticated:
            user = request.user
            if not has_active_workspace(user):
                self.permission_denied(request, message="برای دسترسی، حساب و تعمیرگاه باید فعال باشند.")

            repair_orders = (
                RepairOrder.objects
                .filter(repair_shop=user.repair_shop)
                .select_related(
                    'repair_shop',
                    'customer',
                    'device',
                    'assigned_technician',
                )
            )

            if user.role == User.TECHNICIAN_ROLE:
                repair_orders = repair_orders.filter(
                    assigned_technician=user,
                )

            search = request.query_params.get('search', '').strip()

            if search:
                repair_orders = repair_orders.filter(
                    Q(tracking_code__icontains=search)
                    | Q(customer__name__icontains=search)
                    | Q(customer__phone_number__icontains=search)
                    | Q(customer__available_phone_number__icontains=search)
                )

            scope = request.query_params.get('scope')
            if scope:
                condition = repair_scopes().get(scope)
                if condition is None:
                    return Response(
                        {'detail': 'فیلتر سفارش نامعتبر است.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                repair_orders = repair_orders.filter(condition)

            repair_status = request.query_params.get('status')

            if repair_status:
                try:
                    repair_status = int(repair_status)
                except ValueError:
                    return Response(
                        {'detail': 'وضعیت سفارش نامعتبر است.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                valid_statuses = {
                    choice[0]
                    for choice in RepairOrder.REPAIR_STATUS_CHOICES
                }

                if repair_status not in valid_statuses:
                    return Response(
                        {'detail': 'وضعیت سفارش نامعتبر است.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                repair_orders = repair_orders.filter(
                    repair_status=repair_status,
                )

            technician_id = request.query_params.get('technician_id')

            if (
                technician_id
                and user.role in {
                    User.MANAGER_ROLE,
                    User.RECEPTIONIST_ROLE,
                }
            ):

                try:
                    technician_id = int(technician_id)
                except ValueError:
                    return Response(
                        {'detail': 'شناسه تعمیرکار نامعتبر است.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                repair_orders = repair_orders.filter(
                    assigned_technician_id=technician_id,
                )

            repair_orders = repair_orders.order_by('-created_at')

            paginator = RepairOrderPagination()

            page = paginator.paginate_queryset(
                repair_orders,
                request,
                view=self,
            )

            serializer = RepairOrderSerializer(
                page,
                context={'request': request},
                many=True,
            )

            return paginator.get_paginated_response(serializer.data)

        tracking_code = request.query_params.get('tracking_code', '').strip()

        if not tracking_code:
            return Response(
                {'detail': 'کد پیگیری الزامی است.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not re.fullmatch(r'[A-Za-z0-9]{6,32}', tracking_code):
            return Response(
                {'detail': 'قالب کد پیگیری معتبر نیست.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        repair_order = get_object_or_404(
            RepairOrder.objects.only(
                'tracking_code', 'repair_status', 'final_amount', 'is_paid', 'created_at',
            ),
            tracking_code=tracking_code.upper(),
        )

        serializer = PublicRepairTrackingSerializer(repair_order)

        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request):
        data = request.data
        serializer = RepairOrderSerializer(
            data=data, context={"request": request},)

        serializer.is_valid(raise_exception=True)

        serializer.save()

        return Response(serializer.data, status=status.HTTP_201_CREATED)


class RepairOrderDetailView(APIView):
    authentication_classes = [JWTAuthentication]

    def get_permissions(self):
        if self.request.method in {'PATCH', 'GET', 'HEAD'}:
            permission_classes = [IsAuthenticated, CanUpdateRepairOrder]
        elif self.request.method == 'DELETE':
            permission_classes = [IsAuthenticated, IsManagerOrReceptionist]
        else:
            permission_classes = [IsAuthenticated]

        return [permission() for permission in permission_classes]

    def get(self, request, repair_order_id):
        repair_order = get_object_or_404(
            RepairOrder,
            id=repair_order_id,
            repair_shop_id=request.user.repair_shop_id,
        )

        self.check_object_permissions(request, repair_order)

        serializer = RepairOrderSerializer(
            repair_order, context={"request": request})

        return Response(serializer.data, status=status.HTTP_200_OK)

    def patch(self, request, repair_order_id):
        data = request.data

        with transaction.atomic():
            repair_order = get_object_or_404(
                RepairOrder.objects.select_for_update(),
                id=repair_order_id,
                repair_shop_id=request.user.repair_shop_id,
            )

            self.check_object_permissions(request, repair_order)

            update_serializer = RepairOrderUpdateSerializer(
                repair_order,
                data=data,
                partial=True,
                context={"request": request},
            )

            update_serializer.is_valid(raise_exception=True)

            if "repair_status" in update_serializer.validated_data:
                new_status = update_serializer.validated_data.pop("repair_status")
                try:
                    status_history = repair_order.change_status(
                        new_status=new_status,
                        modified_by=request.user,
                    )
                except ValueError as error:
                    return Response(
                        {"detail": str(error)},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                notification_event = {
                    RepairOrder.WAITING_FOR_PARTS: REPAIR_WAITING_FOR_PARTS,
                    RepairOrder.READY_FOR_DELIVERY: REPAIR_READY,
                }.get(new_status)

                if notification_event:
                    notification, _ = create_repair_notification(
                        repair_order=repair_order,
                        event_type=notification_event,
                        template_key=notification_event,
                        idempotency_key=(
                            f"repair-status-history:{status_history.pk}"
                        ),
                    )
                    schedule_notification_dispatch(notification)

            update_serializer.save()

        serializer = RepairOrderSerializer(
            repair_order, context={"request": request},)

        return Response(serializer.data, status=status.HTTP_200_OK)

    def delete(self, request, repair_order_id):
        repair_order = get_object_or_404(
            RepairOrder,
            id=repair_order_id,
            repair_shop_id=request.user.repair_shop_id,
        )

        has_history = RepairStatusHistory.objects.filter(
            repair_order=repair_order,
        ).exists()

        if has_history:
            return Response(
                {
                    'detail': (
                        'این سفارش وارد فرایند تعمیر شده و قابل حذف نیست؛ '
                        'در صورت نیاز آن را لغو کنید.'
                    ),
                },
                status=status.HTTP_409_CONFLICT,
            )

        repair_order.delete()

        return Response({'detail': 'سفارش تعمیر حذف شد!'}, status=status.HTTP_200_OK)


class RepairOrderHistoryView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated, CanUpdateRepairOrder]

    def get(self, request, repair_order_id):
        repair_order = get_object_or_404(
            RepairOrder,
            id=repair_order_id,
            repair_shop_id=request.user.repair_shop_id,
        )

        self.check_object_permissions(request, repair_order)

        histories = (
            RepairStatusHistory.objects
            .filter(repair_order=repair_order)
            .select_related('modifier')
            .order_by('-modified_at')
        )

        serializer = RepairStatusHistorySerializer(
            histories,
            many=True,
        )

        return Response(serializer.data, status=status.HTTP_200_OK)
