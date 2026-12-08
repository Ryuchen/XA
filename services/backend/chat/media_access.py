"""聊天图片的查看权限。"""
from common.media_access import register_readers


def read_chat_message_image(account, message, application_voice=None):
    from chat.authorization import can_read_session
    return can_read_session(account, message.session)


READERS = {
    'chat.chatmessage': read_chat_message_image,
}
register_readers(READERS)