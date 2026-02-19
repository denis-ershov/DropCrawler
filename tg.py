#!/usr/bin/env python3
"""
Быстрый тест Telegram подключения
Запустите этот скрипт для проверки настроек
"""

import asyncio
import os
from aiogram import Bot
from dotenv import load_dotenv

async def test_telegram():
    load_dotenv()
    
    bot_token = os.getenv('TELEGRAM_BOT_TOKEN')
    chat_id = os.getenv('TELEGRAM_CHAT_ID')
    
    print(f"🔧 Проверка настроек Telegram:")
    print(f"   Bot Token: {'✅ Найден' if bot_token else '❌ Не найден'}")
    print(f"   Chat ID: {'✅ Найден' if chat_id else '❌ Не найден'}")
    
    if not bot_token:
        print("❌ TELEGRAM_BOT_TOKEN не найден в переменных окружения")
        return
        
    if not chat_id:
        print("❌ TELEGRAM_CHAT_ID не найден в переменных окружения")
        return
    
    print(f"\n🤖 Bot Token: {bot_token[:20]}...")
    print(f"🆔 Chat ID: {chat_id}")
    
    bot = Bot(token=bot_token)
    
    try:
        # Получаем информацию о боте
        print(f"\n🔍 Получение информации о боте...")
        bot_info = await bot.get_me()
        print(f"✅ Bot: @{bot_info.username} ({bot_info.first_name})")
        
        # Пробуем отправить сообщение
        print(f"\n📤 Отправка тестового сообщения в чат {chat_id}...")
        
        test_message = """🧪 <b>ТЕСТ ПОДКЛЮЧЕНИЯ DROPBOX MONITOR</b>

✅ Telegram Bot успешно настроен!
🔗 Подключение к чату работает корректно.

<i>Это тестовое сообщение можно удалить.</i>"""
        
        message = await bot.send_message(
            chat_id=chat_id,
            text=test_message,
            parse_mode="HTML"
        )
        
        print(f"✅ Сообщение успешно отправлено!")
        print(f"   Message ID: {message.message_id}")
        print(f"   Chat Type: {message.chat.type}")
        print(f"   Chat Title: {getattr(message.chat, 'title', 'Personal Chat')}")
        
    except Exception as e:
        error_str = str(e).lower()
        print(f"❌ Ошибка: {e}")
        
        if 'chat not found' in error_str:
            print(f"\n🔧 РЕШЕНИЕ:")
            print(f"1. Проверьте правильность TELEGRAM_CHAT_ID")
            print(f"2. Убедитесь что бот добавлен в чат/группу")
            print(f"3. Отправьте /start боту в личных сообщениях")
            print(f"4. Для групп: добавьте бота как администратора")
            
        elif 'unauthorized' in error_str:
            print(f"\n🔧 РЕШЕНИЕ:")
            print(f"1. Проверьте правильность TELEGRAM_BOT_TOKEN")
            print(f"2. Убедитесь что токен активен")
            
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(test_telegram())