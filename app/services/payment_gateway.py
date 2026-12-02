from typing import Protocol

from app.models.enums import PaymentMethod
from app.models.finance import Payment


class PaymentGateway(Protocol):
    def initiate(self, payment: Payment) -> dict: ...


class SandboxGateway:
    def initiate(self, payment: Payment) -> dict:
        if payment.method in (
            PaymentMethod.momo_mtn,
            PaymentMethod.momo_telecel,
            PaymentMethod.momo_at,
        ):
            instruction = "Approve the mobile money prompt on your phone to complete the payment."
        else:
            instruction = "Complete the payment with your provider, then wait for confirmation."
        return {"status": "pending", "instruction": instruction, "checkout_url": None}


_gateway: PaymentGateway = SandboxGateway()


def get_gateway() -> PaymentGateway:
    return _gateway


def set_gateway(gateway: PaymentGateway) -> None:
    global _gateway
    _gateway = gateway
