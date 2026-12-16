from datetime import datetime, timezone
from typing import Optional
from app.integrations.headscale.dto import (
    HeadscaleUserDTO,
    HeadscalePreAuthKeyDTO,
    HeadscaleNodeDTO,
)
from app.integrations.headscale.models import (
    HeadscaleUser,
    HeadscalePreAuthKey,
    HeadscaleNode,
)


def parse_datetime(dt_str: Optional[str]) -> Optional[datetime]:
    if not dt_str or dt_str.startswith("0001-01-01"):
        return None
    try:
        return datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    except ValueError:
        return None


def extract_node_tags(node) -> list[str]:
    """Extrai todas as tags ACL de um DTO ou modelo de nó do Headscale (compatível com v0.26..v0.29+)."""
    raw_tags: list[str] = []
    for attr in ("tags", "validTags", "forcedTags", "valid_tags", "forced_tags"):
        vals = getattr(node, attr, None)
        if vals:
            raw_tags.extend(str(t) for t in vals if t)
    # Preserva ordem sem duplicatas
    return list(dict.fromkeys(raw_tags))


class HeadscaleMapper:
    @staticmethod
    def to_user(dto: HeadscaleUserDTO) -> HeadscaleUser:
        dt = parse_datetime(dto.createdAt)
        return HeadscaleUser(
            id=dto.id,
            name=dto.name,
            created_at=dt if dt is not None else datetime.now(timezone.utc),
        )

    @staticmethod
    def to_preauth_key(dto: HeadscalePreAuthKeyDTO) -> HeadscalePreAuthKey:
        dt = parse_datetime(dto.createdAt)
        user_name = (
            dto.user.name if hasattr(dto.user, "name")
            else (dto.user.get("name") if isinstance(dto.user, dict) else str(dto.user))
        )
        return HeadscalePreAuthKey(
            id=dto.id,
            user=user_name,
            key=dto.key,
            reusable=dto.reusable,
            ephemeral=dto.ephemeral,
            used=dto.used,
            created_at=dt if dt is not None else datetime.now(timezone.utc),
            expiration=parse_datetime(dto.expiration),
        )

    @staticmethod
    def to_node(dto: HeadscaleNodeDTO) -> HeadscaleNode:
        dt = parse_datetime(dto.createdAt)
        if dto.user is not None:
            user_dt = parse_datetime(dto.user.createdAt)
            mapped_user = HeadscaleUser(
                id=dto.user.id,
                name=dto.user.name or "tagged-devices",
                created_at=user_dt if user_dt is not None else datetime.now(timezone.utc),
            )
        else:
            mapped_user = HeadscaleUser(
                id="",
                name="tagged-devices",
                created_at=dt if dt is not None else datetime.now(timezone.utc),
            )

        merged_valid_tags = list(dict.fromkeys([*(dto.validTags or []), *(dto.tags or [])]))
        return HeadscaleNode(
            id=dto.id,
            name=dto.name,
            given_name=dto.givenName or dto.name,
            user=mapped_user,
            machine_key=dto.machineKey,
            node_key=dto.nodeKey,
            ip_addresses=dto.ipAddresses,
            online=dto.online,
            valid_tags=merged_valid_tags,
            forced_tags=list(dto.forcedTags or []),
            created_at=dt if dt is not None else datetime.now(timezone.utc),
            last_seen=parse_datetime(dto.lastSeen),
            expiry=parse_datetime(dto.expiry),
        )
