class InvalidStatusTransitionError(Exception):
    pass


class CartEmptyError(Exception):
    pass


class OrderMinimumAmountError(Exception):
    pass


class DishUnavailableError(Exception):
    pass


class DishNotFoundError(Exception):
    pass


class InvalidOptionError(Exception):
    pass


class CartForbiddenError(Exception):
    pass


class StripeCheckoutError(Exception):
    pass



