"""Одинадцять типів предметів Polyvore Outfits і їх номери ξ ∈ {0, …, 10} для моделі C.

Номер типу - це індекс у списку TYPES. Порядок такий самий, як під час навчання моделі C, тому змінювати його
не можна: інакше модель отримувала б для предметів неправильні вектори типів.
"""
TYPES = ["accessories", "all-body", "bags", "bottoms", "hats", "jewellery",
         "outerwear", "scarves", "shoes", "sunglasses", "tops"]
TYPE_ID = {name: i for i, name in enumerate(TYPES)}
