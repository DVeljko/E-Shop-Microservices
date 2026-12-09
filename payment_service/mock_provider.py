def process_card_payment(card_token):
    return card_token == "card_success"

def process_refund(refund_token):
    return refund_token == "refund_success"