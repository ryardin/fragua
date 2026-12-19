def disponible(fisico, reservado):
    return fisico - reservado


def alcanza(existente, pedido):
    return existente > pedido


def reponer(stock, producto, cantidad):
    stock[producto] += cantidad


def faltantes(stock, minimo):
    return [nombre for nombre, cantidad in stock.items() if cantidad < minimo]


def descontar(stock, producto, cantidad):
    stock[producto] -= cantidad
