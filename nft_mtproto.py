"""Optional MTProto listener for gifts sent to the dedicated receiving user account.

Configure TG_API_ID, TG_API_HASH and TG_SESSION as protected environment variables.
The listener is intentionally disabled unless all three are present and authorized.
"""
import logging
import os

logger = logging.getLogger(__name__)


async def start_nft_mtproto_listener():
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

    @client.on(events.NewMessage(incoming=True))
    async def on_incoming_message(event):
        message = event.message
        action = getattr(message, "action", None)
        if not isinstance(action, (types.MessageActionStarGift, types.MessageActionStarGiftUnique)):
            return
        if not event.is_private:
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
        if sender_id is not None:
            try:
                sender = await event.get_sender()
                sender_username = getattr(sender, "username", None)
            except Exception:
                pass

        # A service-message ID is unique inside this receiving account's private dialog.
        asset_ref = f"mtproto:{event.chat_id}:{message.id}"
        metadata = {
            "message_id": message.id,
            "peer_id": event.chat_id,
            "sender_user_id": sender_id,
            "gift_action": type(action).__name__,
            "gift_id": gift_id,
            "gift_slug": gift_slug,
            "gift_title": title,
            "anonymous": sender_id is None,
        }
        try:
            result = await __import__("asyncio").to_thread(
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
            else:
                logger.warning("Telegram gift queued for admin review: deposit_id=%s", result.get("id"))
        except Exception:
            logger.exception("Could not register incoming Telegram gift (message_id=%s)", message.id)

    me = await client.get_me()
    logger.info("NFT MTProto listener connected as Telegram user id=%s", me.id)
    return client
