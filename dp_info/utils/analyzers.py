# utils/analyzers.py — FileImportanceAnalyzer
from typing import Dict

from dp_info.config import Config


class FileImportanceAnalyzer:
    """Анализатор важности файлов"""

    @staticmethod
    def analyze_file_importance(filename: str, file_type: str = "file") -> Dict:
        """Анализирует важность файла и возвращает детальную информацию"""
        if not filename:
            return {"is_important": False, "priority": "normal", "keywords": [], "message": ""}

        filename_lower = filename.lower()
        found_keywords = []
        priority_level = "normal"
        importance_message = ""

        for keyword in Config.PRIORITY_KEYWORDS:
            if keyword.lower() in filename_lower:
                found_keywords.append(keyword)

        urgent_keywords = []
        for keyword in Config.URGENT_KEYWORDS:
            if keyword.lower() in filename_lower:
                urgent_keywords.append(keyword)
                found_keywords.append(keyword)

        if urgent_keywords:
            priority_level = "urgent"
            importance_message = f"🚨 <b>СРОЧНО:</b> файл содержит: {', '.join(urgent_keywords)}"
        elif found_keywords:
            if any(
                keyword in filename_lower
                for keyword in ["pricelist", "прайс", "price", "precio"]
            ):
                priority_level = "high"
                importance_message = "💰 <b>Важно:</b> файл содержит прайс-лист — возможно, обновлены цены"
            elif any(
                keyword in filename_lower
                for keyword in ["availability", "наличие", "disponibilidad", "stock"]
            ):
                priority_level = "high"
                importance_message = "📦 <b>Важно:</b> файл содержит информацию о наличии — возможно, обновлен склад"
            elif any(
                keyword in filename_lower
                for keyword in ["update", "обновление", "actualizado", "new"]
            ):
                priority_level = "medium"
                importance_message = "🔄 <b>Внимание:</b> файл содержит обновления — проверьте изменения"
            elif any(
                keyword in filename_lower
                for keyword in ["offer", "предложение", "oferta", "discount"]
            ):
                priority_level = "medium"
                importance_message = "🎯 <b>Внимание:</b> файл содержит спецпредложения — возможны новые акции"
            else:
                priority_level = "medium"
                importance_message = f"⭐ <b>Важно:</b> файл содержит ключевые слова: {', '.join(found_keywords[:3])}"

        return {
            "is_important": len(found_keywords) > 0,
            "priority": priority_level,
            "keywords": found_keywords,
            "message": importance_message,
            "urgent": len(urgent_keywords) > 0,
        }

    @staticmethod
    def get_priority_emoji(priority: str) -> str:
        """Возвращает эмодзи для уровня приоритета"""
        emoji_map = {
            "urgent": "🚨",
            "high": "⭐",
            "medium": "🔔",
            "normal": "📄",
        }
        return emoji_map.get(priority, "📄")
