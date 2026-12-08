"""Safe provider error messages shared by structured, tool and legacy requests.

Provider response bodies may contain account identifiers; never send them to the UI.
"""
from ..services import APIError


def check_response(response):
    status = response.status_code
    if status == 200:
        return
    if status in (408, 425, 429) or status >= 500:
        raise APIError('AI hizmeti şu anda yoğun veya yanıt veremiyor. Biraz sonra yeniden dene.', 503, 'ai_retryable')
    if status == 401:
        message = 'AI sağlayıcısı API anahtarını kabul etmedi. Bağlantı ayarları kontrol edilmeli.'
    elif status == 402:
        message = 'AI sağlayıcısındaki kullanım hakkı tükenmiş. Sağlayıcı hesabı kontrol edilmeli.'
    elif status in (403, 404, 410):
        message = 'AI sağlayıcısında bu model için erişim bulunmuyor. Model ve hesap erişimi kontrol edilmeli.'
    elif status in (400, 413, 422):
        message = 'AI sağlayıcısı isteği kabul etmedi. İstek veya model ayarları kontrol edilmeli.'
    else:
        message = 'AI sağlayıcısı isteği tamamlayamadı. Bağlantı ayarları kontrol edilmeli.'
    raise APIError(message, 502, 'ai_provider')
