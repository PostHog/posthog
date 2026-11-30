// @bun
// src/lib/helper.ts
function checkout(cart) {
  if (cart.length === 0) {
    throw new Error("The cart is empty");
  }
  return cart.length;
}

// src/index.ts
try {
  checkout([]);
} catch (error) {
  console.log(error.stack);
}

//# debugId=2DA13D33191C610164756E2164756E21
