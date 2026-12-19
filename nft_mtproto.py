"""Optional MTProto listener for gifts sent to the dedicated receiving user account.

Configure TG_API_ID, TG_API_HASH and TG_SESSION as protected environment variables.
The listener is intentionally disabled unless all three are present and authorized.
"""
import asyncio
import logging
import os

logger = logging.getLogger(__name__)


async def start_nft_mtproto_listener(bot=None):
    api_id = (os.getenv("TG_API_ID") or "").strip()
    api_hash = (os.getenv("TG_API_HASH") or "").strip()
    session = (os.getenv("TG_SESSION") or "").strip()
    if not (api_id and api_hash and session):
        logger.info("NFT MTProto listener disabled: TG_API_ID/TG_API_HASH/TG_SESSION not configured")
        return None

    from telethon import TelegramClient, events, types, utils
    from telethon.sessions import StringSession
    import database

    client = TelegramClient(StringSession(session), int(api_id), api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("TG_SESSION is not authorized; re-create the protected MTProto session")

    @client.on(events.Raw)
    async def on_raw_update(update):
        # Telegram delivers gifts as messageService, not an ordinary text message.
        message = getattr(update, "message", None)
        if not isinstance(message, types.MessageService):
            return
        peer = getattr(message, "peer_id", None)
        if not isinstance(peer, types.PeerUser):
            return
        action = getattr(message, "action", None)
        # Зачисляем только коллекционные NFT (Unique). Обычные Telegram-подарки не считаются NFT-депозитом.
        if not isinstance(action, types.MessageActionStarGiftUnique):
            return
        # Зачисляем только входящий transfer, а не апгрейд/сохранение/исходящую передачу.
        if not getattr(action, "transferred", False) or getattr(message, "out", False):
            return

        gift = getattr(action, "gift", None)
        gift_id = getattr(gift, "id", None)
        gift_slug = getattr(gift, "slug", None)
        title = getattr(gift, "title", None) or (
            f"Telegram collectible {gift_slug}" if gift_slug else
            f"Telegram gift #{gift_id}" if gift_id is not None else "Telegram gift"
        )

        sender_peer = getattr(action, "from_id", None)
        sender_id = utils.get_peer_id(sender_peer) if sender_peer is not None else None
        sender_username = None
        if sender_peer is not None:
            try:
                sender = await client.get_entity(sender_peer)
                sender_username = getattr(sender, "username", None)
            except Exception:
                pass

        peer_id = utils.get_peer_id(peer)
        # Message IDs are unique inside the sender/receiver private dialog.
        asset_ref = f"mtproto:{peer_id}:{message.id}"
        metadata = {
            "message_id": message.id,
            "peer_id": peer_id,
            "sender_user_id": sender_id,
            "gift_action": type(action).__name__,
            "gift_id": gift_id,
            "gift_slug": gift_slug,
            "gift_title": title,
            "anonymous": sender_id is None,
        }
        try:
            result = await asyncio.to_thread(
                database.register_nft_deposit,
                asset_ref,
                sender_user_id=sender_id,
                sender_username=sender_username,
                gift_name=title,
                icon="💠",
                value_rub=0,
                raw_metadata=metadata,
            )
            if result.get("duplicate"):
                logger.info("Duplicate Telegram gift event ignored: deposit_id=%s", result.get("id"))
            elif result.get("status") == "credited":
                logger.info("Telegram gift credited: deposit_id=%s user_gift_id=%s", result.get("id"), result.get("user_gift_id"))
                if bot and sender_id is not None:
                    try:
                        await bot.send_message(sender_id, f"💠 Ваш Telegram-подарок «{title}» получен и добавлен в инвентарь Lucky Stars.")
                    except Exception:
                        logger.info("Could not notify sender about credited NFT gift (user_id=%s)", sender_id)
            else:
                logger.warning("Telegram gift queued for admin review: deposit_id=%s", result.get("id"))
        except Exception:
            logger.exception("Could not register incoming Telegram gift (message_id=%s)", message.id)

    me = await client.get_me()
    if (me.username or "").lower() != "relayerluckystars":
        await client.disconnect()
        raise RuntimeError("TG_SESSION belongs to the wrong Telegram account; expected @relayerluckystars")
    logger.info("NFT MTProto listener connected as @relayerluckystars (user id=%s)", me.id)
    return client
