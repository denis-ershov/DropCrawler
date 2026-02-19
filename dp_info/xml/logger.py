# xml/logger.py — SimpleXMLLogger
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from xml.dom import minidom

import xml.etree.ElementTree as ET

import logging

xml_module_logger = logging.getLogger("xml_logger")


class SimpleXMLLogger:
    """
    Простой XML логгер для детального логирования процесса на русском языке.
    Создает XML файл аналогично dropbox_monitor.log но в XML формате.
    """

    def __init__(self, log_dir: str = "logs"):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_filename = f"dropbox_monitor_{timestamp}.xml"
        self.log_path = self.log_dir / self.log_filename
        self.root = ET.Element("dropbox_monitor_log")
        self.root.set("start_time", datetime.now().isoformat())
        self.root.set("log_file", self.log_filename)
        info = ET.SubElement(self.root, "session_info")
        ET.SubElement(info, "start_time").text = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        ET.SubElement(info, "log_file_path").text = str(self.log_path)
        ET.SubElement(info, "working_directory").text = str(Path.cwd())
        self.logs_section = ET.SubElement(self.root, "execution_log")
        self.lock = threading.Lock()
        self._save_xml()
        xml_module_logger.info(f"✅ XML лог создан: {self.log_path}")

    def log(self, level: str, message: str, details: Optional[Dict[str, Any]] = None) -> None:
        with self.lock:
            log_entry = ET.SubElement(self.logs_section, "log_entry")
            log_entry.set("timestamp", datetime.now().isoformat())
            log_entry.set("level", level)
            ET.SubElement(log_entry, "message").text = message
            if details:
                details_elem = ET.SubElement(log_entry, "details")
                for key, value in details.items():
                    detail = ET.SubElement(details_elem, "detail")
                    detail.set("key", key)
                    if isinstance(value, (dict, list)):
                        detail.text = json.dumps(value, ensure_ascii=False, indent=2)
                    else:
                        detail.text = str(value)
            self._save_xml()

    def info(self, message: str, **details: Any) -> None:
        self.log("INFO", message, details)

    def warning(self, message: str, **details: Any) -> None:
        self.log("WARNING", message, details)

    def error(self, message: str, **details: Any) -> None:
        self.log("ERROR", message, details)

    def debug(self, message: str, **details: Any) -> None:
        self.log("DEBUG", message, details)

    def start_section(self, section_name: str, description: Optional[str] = None) -> Any:
        with self.lock:
            section = ET.SubElement(self.logs_section, "section")
            section.set("name", section_name)
            section.set("start_time", datetime.now().isoformat())
            if description:
                ET.SubElement(section, "description").text = description
            self._save_xml()
            return section

    def end_section(
        self,
        section_name: str,
        status: str = "completed",
        message: Optional[str] = None,
    ) -> None:
        with self.lock:
            sections = self.logs_section.findall(f"section[@name='{section_name}']")
            if sections:
                section = sections[-1]
                section.set("end_time", datetime.now().isoformat())
                section.set("status", status)
                start_time = datetime.fromisoformat(section.get("start_time"))
                duration = (datetime.now() - start_time).total_seconds()
                section.set("duration_seconds", str(round(duration, 2)))
                if message:
                    ET.SubElement(section, "result").text = message
            self._save_xml()

    def finalize(self, final_status: str = "completed", summary: Optional[str] = None) -> None:
        with self.lock:
            self.root.set("end_time", datetime.now().isoformat())
            self.root.set("status", final_status)
            start_time = datetime.fromisoformat(self.root.get("start_time"))
            total_duration = (datetime.now() - start_time).total_seconds()
            self.root.set("total_duration_seconds", str(round(total_duration, 2)))
            if summary:
                ET.SubElement(self.root, "final_summary").text = summary
            stats = ET.SubElement(self.root, "statistics")
            ET.SubElement(stats, "total_log_entries").text = str(
                len(self.logs_section.findall(".//log_entry"))
            )
            ET.SubElement(stats, "info_messages").text = str(
                len(self.logs_section.findall(".//log_entry[@level='INFO']"))
            )
            ET.SubElement(stats, "warnings").text = str(
                len(self.logs_section.findall(".//log_entry[@level='WARNING']"))
            )
            ET.SubElement(stats, "errors").text = str(
                len(self.logs_section.findall(".//log_entry[@level='ERROR']"))
            )
            ET.SubElement(stats, "sections_completed").text = str(
                len(self.logs_section.findall("section"))
            )
            self._save_xml()
            xml_module_logger.info(f"✅ XML лог завершен: {self.log_path}")

    def _save_xml(self) -> None:
        try:
            rough_string = ET.tostring(self.root, encoding="unicode")
            reparsed = minidom.parseString(rough_string)
            pretty_xml = reparsed.toprettyxml(indent="  ")
            lines = [line for line in pretty_xml.split("\n") if line.strip()]
            with open(self.log_path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
        except Exception as e:
            xml_module_logger.error(f"Ошибка сохранения XML лога: {e}")

    def get_log_path(self) -> str:
        return str(self.log_path)
